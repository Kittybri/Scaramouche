"""Single-owner asyncio session; receive threads only enqueue bounded PCM."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import hashlib
import io
import os
import queue
import random
import re
import subprocess
import time
from collections import Counter, deque
from difflib import SequenceMatcher
from enum import Enum

from . import names
from .speech import Limits, Segmenter, cap_spoken, is_phantom, speakable, spoken_pieces

_INTERRUPT_ACK_TTS_TIMEOUT = 5.0
_INTERRUPT_ACK_PLAYBACK_TIMEOUT = 8.0


def _transcript_digest(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


_PIPELINE_MARKERS = re.compile(r"CALL_TRANSCRIPT_(BEGIN|END)|VOICE_LENGTH:", re.I)


def _plain(text: str) -> str:
    """A name or a spoken line as written into the transcript: it can never imitate the markers that frame it."""
    return _PIPELINE_MARKERS.sub(
        lambda m: f"CALL TRANSCRIPT {m.group(1).upper()}" if m.group(1) else "VOICE LENGTH ", text or "",
    )


def needs_immediate_voice_help(text: str) -> bool:
    """Do not put a character quip before a possible request for real help."""
    return bool(re.search(
        r"\b(?:help|emergency|ambulance|hospital|paramedic|medic(?:al)?|doctor|"
        r"seizure|stroke|heart attack|chest pain|can'?t breathe|cannot breathe|"
        r"breath(?:e|ing)|bleed(?:ing)?|overdose|poison(?:ed|ing)?|"
        r"suicid(?:e|al)|self[- ]harm|injur(?:y|ed)|hurt|pain|"
        r"unconscious|unresponsive|faint(?:ed|ing)?|collaps(?:e|ed)|"
        r"(?:not|isn'?t|won'?t) waking|attack(?:ed)?|assault(?:ed)?|"
        r"fire|burn(?:ing)?|danger|unsafe|dying|dead|abuse|trauma|"
        r"crying|scared|panic|password|secret|911|999|112)\b",
        text or "", re.I,
    ))


_INTERRUPTION_LINES = (
    "Why did you interrupt me?",
    "You couldn't wait until I finished?",
    "Bold of you to cut me off. Go on.",
)
# Reactions are made this long after joining, once nothing else is being voiced (a join greeting goes first).
_REACTION_WARMUP_S = 8.0

# "No artificial sentence limit" let him monologue for minutes; the longer kind of reply is now a few sentences.
FREE_LENGTH = (
    "Say as much as the moment needs, the way people talk, not write: usually a few sentences; longer only for a "
    "story or an explanation they asked for."
)
SHORT_LENGTH = (
    "Keep this reply short, the way people talk: one or two sentences, unless they asked for a story or an "
    "explanation."
)
STORY_LENGTH = (
    "If they asked for a story or an explanation, tell it the way you would out loud, in up to about ten sentences; "
    "otherwise keep to a few."
)
# The most he says in one reply, whatever the model writes: cut at the last whole sentence that fits.
SPOKEN_LIMITS = {"short": 300, "long": 600, "story": 1400}
# Asking him for a story or an explanation unlocks the longest tier: "tell me a story", "read us a story", "tell us
# about the Fatui", "can you explain...", "explain why you left", "walk us through it", "what's the lore". It must be
# put to him: a topic word ("I love lore"), a report ("she told me the news in detail"), an offer ("I can explain
# why"), a refusal ("don't explain") or a saying ("tell me about it", "long story short") does not count.
_LENGTH_REQUEST = re.compile(
    r"\b(?:tell|read)\s+(?:me|us)\s+(?:(?:a|another|the|your|some|that|this)\s+)?(?:[\w'-]+\s+){0,2}?stor(?:y|ies)\b"
    r"|(?:^|[,.;!?]\s*|\bplease\s+|\bnow\s+|\bso\s+)(?:tell|read)\s+(?:a|another|the|your|some)\s+"
    r"(?:[\w'-]+\s+){0,2}?stor(?:y|ies)\b"
    r"|\bstory\s*time\b"
    r"|\btell\s+(?:me|us)\s+(?:about\s+(?!it\b)|everything\b)"
    r"|\btell\s+(?:me|us)\b[^.?!]{0,30}\bin\s+(?:more\s+|great\s+|full\s+)?detail\b"
    r"|\b(?:can|could|would|will)\s+you\s+(?:please\s+)?(?:explain|describe)\b"
    r"|(?:^|[,.;!?]\s*|\bplease\s+|\bnow\s+|\bso\s+)(?:explain|describe)\b"
    r"|\bwalk\s+(?:me|us)\s+through\b"
    r"|\b(?:what(?:'s|\s+is)|tell\s+(?:me|us))\s+(?:the|your)\s+lore\b",
    re.I,
)
_REFUSAL = re.compile(r"\b(?:don't|dont|do\s+not|doesn't|no|never|not|stop|without)\b", re.I)


def _plain_apostrophes(text):
    return (text or "").replace("’", "'").replace("‘", "'")


def asks_for_length(text):
    """Whether they asked him for a story or an explanation, and did not refuse one in the same breath."""
    text = _plain_apostrophes(text)
    for match in _LENGTH_REQUEST.finditer(text):
        if not _REFUSAL.search(re.split(r"[,.;!?]", text[: match.start()])[-1]):
            return True
    return False


# A line that stops where a sentence cannot end or trails off: the speaker is most likely still going ("I thought the
# answer was", "I was going to say", "and then the", "um", "...", a comma). Finished answers ("I think so", "Yes, I
# am", "I already told her.") are not held up.
_TRAILS_OFF = re.compile(r"(?:,|\.\.\.|…|-|—)\s*$")
_NEVER_ENDS = re.compile(r"\b(?:the|a|an|and|or|but|because|if|than|my|your|our|their|um+|uh+|er+|erm)\.?\s*$", re.I)
_ENDS_BARE = re.compile(r"\b(?:to|of|for|with|from|into|about|in|on|at|by|like|whether|until|unless)\s*$", re.I)
_UNFINISHED_PHRASE = re.compile(
    r"(?:\b(?:the|my|your|his|her|our|their|this|that)\s+[\w'-]+\s+(?:is|was|are|were)"
    r"|\b(?:going|want|wanted|trying|meant|have|had|need|needed|gonna)\s+(?:to\s+)?(?:say|ask|tell\s+you)"
    r"|\band\s+(?:then|so)|\bI\s+(?:thought|think|mean|guess)\s+that)\.?\s*$",
    re.I,
)
# How long after someone stopped an unfinished line waits for them to go on: the same window in which their next
# words are joined to it.
CONTINUATION_WINDOW_S = 2.0
# The words the listener has always taken as "more is coming" (maybe, because, and, but, so, ...): their short wait
# stays, so an urgent second half ("Scaramouche, maybe... this is serious, I need help") reaches the router with
# the first. "I think so" waits this long at most, not the unfinished-sentence window.
_CONTINUATION_CUE = re.compile(r"(?:\b(?:maybe|because|and|but|so)|\.\.\.)\s*$", re.I)
CUE_WAIT_S = 0.45
# How long after he stops speaking a word-for-word repeat of his line can still be his own echo.
ECHO_TAIL_S = 3.0
# How long lines said aloud stay in the call transcript (and in memory).
CALL_WINDOW_S = 180
# Never cut short: distress, or a plain request for urgent help. Narrower than personality.urgent(), which also
# counts "Are you serious?" or "It's not an emergency" (to stop banter) and let ordinary replies run on.
_ASKS_FOR_HELP = re.compile(
    r"\b(?:i|we)\s+(?:really\s+|actually\s+|seriously\s+)?need\s+(?:your\s+|some\s+)?help\b"
    r"|\b(?:this\s+is|it's|we\s+have|there's)\s+an?\s+emergency\b"
    r"|\bcall\s+(?:911|999|112|an\s+ambulance|the\s+police)\b",
    re.I,
)


# Asked to go on, as the whole of what was said: "please don't stop", "keep going", "go on", "take your time".
# The words alone are not enough: "Scara, I can't go on like this" is distress and "Go ahead, what's your favorite
# game?" a question, and both used to be ignored while he talked. Every part of the line must be one of these
# (or a filler, his name, or "I'm listening" next to one), with no question and nothing that needs an answer.
_GO_ON_OBJECT = (
    r"(?:\s+(?:with\s+|telling\s+|reading\s+|explaining\s+)?(?:it|that|this|the|your)"
    r"(?:\s+(?:story|tale|one|thing|part|bit|explanation|list))?)?"
)
_GO_ON_PHRASE = (
    r"(?:(?:you\s+(?:can|may)|feel\s+free\s+to)\s+)?(?:"
    r"(?:don'?t|do\s+not|never)\s+stop(?:\s+(?:now|yet|there|talking))?"
    r"|keep\s+(?:on\s+)?(?:going|talking)|go\s+on|carry\s+on|continue|proceed|go\s+ahead"
    r"|(?:there'?s\s+|there\s+is\s+)?no\s+(?:hurry|rush)|take\s+your\s+time"
    r"|don'?t\s+(?:let\s+(?:me|us)\s+stop\s+you|mind\s+(?:me|us))"
    r")" + _GO_ON_OBJECT
)
_GO_ON_FILLER = (
    r"(?:oh|ok|okay|um|uh|hey|yeah|yes|yep|yup|no|nah|nope|sorry|oops|please|just|well|so|alright|right|sure"
    r"|actually|now|and|but|haha|lol|mm|hmm|mhm|my\s+bad)"
)
_GO_ON = re.compile(
    rf"(?:{_GO_ON_FILLER}\s+)*{_GO_ON_PHRASE}(?:\s+(?:and\s+)?{_GO_ON_PHRASE})*(?:\s+{_GO_ON_FILLER})*", re.I
)
_ONLY_FILLER = re.compile(rf"{_GO_ON_FILLER}(?:\s+{_GO_ON_FILLER})*", re.I)
_LISTENING = re.compile(  # "keep going, I'm listening": only next to a request to go on
    r"(?:i'?m|i\s+am|we'?re|we\s+are)\s+(?:still\s+)?(?:listening|all\s+ears|here)", re.I
)
# Said instead of answering a spoken credential (text chat refuses one the same way).
CREDENTIAL_WARNING = "Keep credentials out of the call. If that was a real one, change it. I won't pass it on."


def _without_names(clause):
    return " ".join(
        word for word in re.findall(r"[a-z0-9']+", clause.lower())
        if not any(names._word_is(word.replace("'", ""), bot) for bot in ("scaramouche", "wanderer"))
    )


def asks_to_go_on(text):
    """The whole line asks him to go on: "Don't stop, keep going", "Sorry, go ahead", "No rush, take your time"."""
    text = _plain_apostrophes(text or "")
    if "?" in text or needs_full_answer(text):
        return False
    clauses = [_without_names(part) for part in re.split(r"[.,!;:…]+|\s[-–—]+\s", text)]
    asked = False
    for clause in filter(None, clauses):
        if _GO_ON.fullmatch(clause):
            asked = True
        elif not (_ONLY_FILLER.fullmatch(clause) or _LISTENING.fullmatch(clause)):
            return False  # something else was said too: "Go on. Actually, stop", "Keep going with your plan, it's bad"
    return asked


def discloses_credential(text):
    """The text chat's credential check: such a line never reaches the model, the call transcript or a feature."""
    from interaction_policy import credential_disclosure

    return credential_disclosure(_plain_apostrophes(text))


def unfinished_sentence(text):
    text = _plain_apostrophes(text).strip()
    return any(rule.search(text) for rule in (_TRAILS_OFF, _NEVER_ENDS, _ENDS_BARE, _UNFINISHED_PHRASE))


def needs_full_answer(text):
    from awareness_features import classify_safety

    text = _plain_apostrophes(text)
    return classify_safety(text).protective or bool(_ASKS_FOR_HELP.search(text))


def short_reply_odds(mood) -> float:
    """Chance that a spoken reply is kept short: even at a neutral mood (0), curter the more irritated he is with
    this person (0.8 at -10), more talkative the more pleased (0.2 at +10)."""
    try:
        mood = max(-10, min(10, int(mood or 0)))
    except (TypeError, ValueError):
        mood = 0
    return 0.5 - 0.03 * mood


@functools.lru_cache(maxsize=1)
def level_options() -> str:
    """FFmpeg output options that bring every clip to the same loudness (EBU R128), or "" if unavailable.

    Fish clips came out at whatever loudness each one had, and the two bots differed. VOICE_LOUDNESS_LUFS sets the
    target (default -18; "off" disables it). An ffmpeg without the loudnorm filter plays clips as before.
    """
    target = (os.getenv("VOICE_LOUDNESS_LUFS") or "-18").strip().lower()
    if target in {"off", "none", "false", "no"}:
        return ""
    try:
        lufs = max(-30.0, min(-10.0, float(target)))
    except ValueError:
        lufs = -18.0
    try:
        filters = subprocess.run(
            ["ffmpeg", "-hide_banner", "-filters"], capture_output=True, text=True, timeout=10
        ).stdout
    except Exception:
        return ""
    if " loudnorm " not in filters:
        return ""
    return f"-af loudnorm=I={lufs:g}:TP=-2:LRA=11"


def is_interrupt_keyword(text: str, name: str) -> bool:
    """Recognize short spoken barge-in commands despite ordinary STT variation."""
    if asks_to_go_on(text):  # "Please don't stop telling that story" stopped him
        return False
    words = names.words(text)
    while words and words[0] in names.FILLERS:
        words.pop(0)
    if not words:
        return False

    # A command may follow the character's name or a little ASR filler. Keep the
    # window short so a later conversational use of these words is not a barge-in.
    opening = words[:6]
    if any(word in {"wait", "stop", "listen", "skip", "shush", "shh"} for word in opening):
        return True
    # "No!" opens the line (after his name at most): "there is no hurry" is no command
    span = names._name_span(words, name, opening=True)
    if words[0] == "no" or (span and words[span:span + 1] == ["no"]):
        return True
    if any(
        opening[index : index + 2] in (["hold", "on"], ["shut", "up"], ["be", "quiet"])
        for index in range(max(0, len(opening) - 1))
    ):
        return True
    if words == ["quiet"]:
        return True
    # The old name-only barge-in, accepting the ways speech recognition splits
    # or misspells the character name (shared rules in names.py).
    return names.addressed_at_opening(text, name)


_BACKCHANNEL = frozenset({
    "yeah", "yes", "yep", "yup", "ok", "okay", "kay", "k", "right", "sure", "alright", "fine", "true", "mhm", "mmhm",
    "mm", "hmm", "uh", "huh", "ah", "oh", "wow", "lol", "haha", "ha", "nice", "cool",
})
# His memory labels his spoken lines "[voice spoken] ..."; the model copied the label into its replies, even in
# place of a name ("[voice spoken], you've managed..."), and every copy was stored and copied again.
_MEMORY_LABEL = re.compile(r"\[\s*voice\s+(?:spoken|message|note)\s*\]\s*,?\s*", re.I)


def is_backchannel(text: str) -> bool:
    """A listener's "okay", "yeah", "mm-hmm": up to three words, all of them acknowledgements."""
    found = names.words(text)
    return 0 < len(found) <= 3 and all(word in _BACKCHANNEL for word in found)


def talks_over(text: str) -> bool:
    """Real words, not just an acknowledgement: enough to stop him when said over him."""
    return bool(names.words(text)) and not is_backchannel(text) and not asks_to_go_on(text)


def names_bot_in_opening(text: str, name: str) -> bool:
    """A nonfocused speaker must address this bot to interrupt others."""
    return names.addressed_at_opening(text, name)


def is_spoken_leave_command(text: str, name: str) -> bool:
    """A short spoken request for this character to leave (names.leave_intent): "<name>, leave the voice chat",
    "leave the call, <name>", a plain "leave the voice channel". It used to accept only the exact words
    "<name> leave voice channel", so anything else got an ordinary reply and he stayed."""
    return names.leave_intent(text, name)


class State(str, Enum):
    IDLE = "IDLE"
    LISTENING = "LISTENING"
    USER_SPEAKING = "USER_SPEAKING"
    TRANSCRIBING = "TRANSCRIBING"
    THINKING = "THINKING"
    SYNTHESIZING = "SYNTHESIZING"
    BOT_SPEAKING = "BOT_SPEAKING"
    INTERRUPTING = "INTERRUPTING"
    CANCELLED = "CANCELLED"
    RECOVERING = "RECOVERING"


async def prepare_level_options():
    """Run the one-time FFmpeg filter check off the event loop: it can take seconds (10 s timeout), and done on
    the first join it froze the whole bot. Later calls of level_options() return the cached answer."""
    return await asyncio.to_thread(level_options)


class Playback:
    def __init__(self, vc):
        self.vc, self.done, self.source = vc, None, None
        self.options = level_options()

    async def play(self, audio):
        import discord

        if not audio or len(audio) > 8_000_000 or self.vc.is_playing():
            raise RuntimeError("playback_unavailable")
        loop = asyncio.get_running_loop()
        done = self.done = loop.create_future()
        source = self.source = discord.FFmpegPCMAudio(
            io.BytesIO(audio), pipe=True, options=self.options or None
        )

        def complete(error):
            if not done.done():
                done.set_result(not bool(error))

        try:
            self.vc.play(
                source, after=lambda error: loop.call_soon_threadsafe(complete, error)
            )
            return await asyncio.wait_for(asyncio.shield(done), 90)
        finally:
            if self.done is done:
                await self.stop()
                self.done = self.source = None
            source.cleanup()

    async def stop(self):
        # VoiceRecvClient.stop() also stops LISTENING. Never call it here.
        if self.source is not None:
            player = getattr(self.vc, "_player", None)
            getattr(self.vc, "stop_playing", self.vc.stop)()
            # Wait for the send thread to exit before another chunk can start.
            if player is not None:
                await asyncio.to_thread(player.join, 1)
                if player.is_alive():
                    raise RuntimeError("playback_stop_timeout")
        if self.done and not self.done.done():
            self.done.set_result(False)


class Session:
    def __init__(
        self,
        *,
        channel_id,
        initiator,
        name,
        backend,
        stt,
        playback,
        respond,
        synthesize,
        remember,
        notify,
        on_spoken_leave=None,
        limits=Limits(),
        vad=None,
        on_failed=None,
        mood_of=None,
        name_of=None,
        privacy_epoch=None,
        deletion_pending=None,
        privacy=None,
    ):
        self.channel_id, self.initiator, self.name = channel_id, initiator, name.lower()
        self.backend, self.stt, self.playback = backend, stt, playback
        self.respond, self.synthesize, self.remember, self.notify = (
            respond,
            synthesize,
            remember,
            notify,
        )
        self.on_spoken_leave = on_spoken_leave
        self.on_failed = on_failed
        self.mood_of = mood_of  # async uid -> his mood toward that person (-10..10), for reply length
        self.reaction_audio = {}  # interruption reaction line -> audio made ahead of time
        self.last_spoken = ""  # the last line he voiced, as written
        self.name_of = name_of  # uid -> display name, for the call transcript
        # uid -> their data deletion epoch, which moves on as a deletion of their data starts: an answer is current
        # only while it stays what it was when the answer began
        self.privacy_epoch = privacy_epoch
        # async uid -> whether a deletion for them is running or left unfinished (nothing new enters transcript/features)
        self.deletion_pending = deletion_pending
        # Optional privacy deletion coordinator (or zero-arg callable returning it) for fencing feature writes.
        self.privacy = privacy
        self.privacy_check_failures = 0
        # What was said aloud in the call lately, by everyone in it and by him: (time, uid or None for him, text).
        # His replies only saw his one-on-one history with the speaker, so in a group call he lost track.
        self.call_log = deque(maxlen=14)
        self._call_meta = deque(maxlen=14)
        self._transcript_snapshots = {}
        # A newcomer he greeted may answer for a short while without the person he was talking with losing the
        # conversation: uid -> until when their lines count as addressed to him.
        self.welcome_until = {}
        # uid -> the credential warning he still owes them, said once his current reply ends
        self.owed_warnings = {}
        # uid -> when he last finished saying something to them out loud (a greeting's welcome waits for it)
        self.delivered_at = {}
        self.stt_failures, self.stt_failing_since = 0, 0.0
        self.leave_requested = False
        self.leave_task = None
        self.limits, self.segmenter = limits, Segmenter(limits, vad, self._speaker_privacy_state)
        self.participants, self.epochs = set(), Counter()
        self.focus, self.focus_until = initiator, 0.0
        self.mode, self.interrupt_mode = "CONVERSATION", "KEYWORD"
        self.user_interrupt = {}
        self.state, self.active = State.IDLE, False
        self.generation, self.current_user = 0, None
        self.response_task = None
        self.pending_response_task = None
        self.pending_response_user = None
        self.workers = []
        self.jobs = asyncio.Queue(maxsize=limits.stt_queue)
        self.provider_slots = {"llm": asyncio.Lock(), "tts": asyncio.Lock()}
        self.providers = set()
        self.metrics = Counter()
        self.events = deque(maxlen=16)
        self.interruption = None
        self._acknowledgement_playing = False
        self.completed, self.total = 0, 0
        self.last_speech, self.started = 0.0, time.monotonic()
        self.reported_failures = set()
        self.recent_outputs = deque(maxlen=4)
        self.spoke_until = 0.0  # when the bot's last spoken line finished playing
        # each remembered line's latest (began, ended) playing time, ended None while it plays, plus a bounded deque
        # of every remembered occurrence's interval so repeating the same line does not lose the earlier one's timing
        self.said_at = {}
        self.said_intervals = {}
        self.feature_router = None

    def busy(self):
        return bool(self.response_task and not self.response_task.done())

    def listener(self):
        """Who he is speaking to right now: the person his current reply is for, else the person he is talking
        with. Talking over him stops him only from them. While he answered a newcomer it used to be the person he
        had been talking with before (whose words stopped him) instead of the newcomer (whose words did not)."""
        if self.busy() and self.current_user is not None:
            return self.current_user
        return self.focus

    def clear_pending_response(self):
        task = self.pending_response_task
        self.pending_response_task = self.pending_response_user = None
        if task and not task.done():
            task.cancel()
            self.metrics["dropped_pending_responses"] += 1
        return task

    def decision(self, kind, uid):
        """Bounded diagnostics: categories and attribution, never speech content."""
        self.metrics[kind] += 1
        self.events.append(
            {"type": kind, "at": time.monotonic(), "speaker_id": uid}
        )

    def _privacy(self):
        if callable(self.privacy):
            return self.privacy()
        if self.privacy is not None:
            return self.privacy
        return getattr(
            getattr(getattr(self.feature_router, "owner", None), "service", None),
            "privacy",
            None,
        )

    def _privacy_epoch_of(self, uid):
        privacy = self._privacy()
        if privacy is not None:
            return privacy.write_epoch(uid)
        if self.privacy_epoch is not None:
            return self.privacy_epoch(uid)
        return None

    def _speaker_privacy_state(self, uid):
        privacy = self._privacy()
        p_epoch = self._privacy_epoch_of(uid)
        deleting = bool(privacy.deleting(uid)) if privacy is not None else False
        return p_epoch, deleting

    def _received_privacy(self, uid, frame):
        """The speaker's privacy state for a frame: as the receive backend recorded it on arrival (a frame can wait in
        the queue while a deletion starts and finishes), combined with the state now."""
        p_epoch, deleting = self._speaker_privacy_state(uid)
        received = frame[3] if len(frame) > 3 else None
        if received is not None:
            r_epoch, r_deleting = received
            deleting = deleting or bool(r_deleting)
            if r_epoch is not None:
                p_epoch = r_epoch  # the epoch it was spoken at; a later one means it predates a deletion
        return p_epoch, deleting

    @staticmethod
    def _transcript_digest(text: str) -> str:
        return _transcript_digest(text)

    def _drop_transcript_snapshot(self, digest: str) -> None:
        if digest:
            self._transcript_snapshots.pop(digest, None)

    def _contributor_snapshot(self, uids):
        return {
            cid: (self.epochs[cid], self._privacy_epoch_of(cid))
            for cid in uids
            if cid is not None
        }

    def _contributors_current(self, snapshot):
        if not snapshot:
            return True
        privacy = self._privacy()
        for cid, (spk_epoch, p_epoch) in snapshot.items():
            if self.epochs[cid] != spk_epoch:
                return False
            if privacy is not None:
                if privacy.deleting(cid) or privacy.write_epoch(cid) != p_epoch:
                    return False
            if p_epoch is not None and self.privacy_epoch is not None:
                if self.privacy_epoch(cid) != p_epoch:
                    return False
        return True

    async def _transcribe_pcm(self, pcm, still):
        if still is not None and not still():
            return ""
        return await self.stt.transcribe(pcm, still=still)

    async def feature_event(self, kind, uid=0, text="", data=None, *, privacy_epoch=None, still=None):
        if not self.feature_router:
            return {}
        from .personality import VoiceEvent

        event = VoiceEvent(kind, uid, text, data)
        privacy = self._privacy()
        handle = self.feature_router.handle_event
        if uid and kind in {"utterance_completed", "bot_spoken", "user_left"}:
            spk_epoch = self.epochs[uid]
            p_epoch = self._privacy_epoch_of(uid) if privacy_epoch is None else privacy_epoch
            outer_still = still

            def event_still():
                if not self.active:
                    return False
                if kind != "user_left":
                    if uid not in self.participants or self.epochs[uid] != spk_epoch:
                        return False
                if privacy is not None:
                    if privacy.deleting(uid) or privacy.write_epoch(uid) != p_epoch:
                        return False
                elif p_epoch is not None and self.privacy_epoch is not None:
                    if self.privacy_epoch(uid) != p_epoch:
                        return False
                if outer_still is not None and not outer_still():
                    return False
                return True

            if privacy is not None:
                try:
                    async with privacy.writes(uid, p_epoch) as may_write:
                        if not may_write or not event_still():
                            return {}
                        return await handle(event, still=event_still) or {}
                except asyncio.CancelledError:
                    raise
                except Exception:
                    self.metrics["feature_errors"] += 1
                    return {}
            try:
                if not event_still():
                    return {}
                return await handle(event, still=event_still) or {}
            except asyncio.CancelledError:
                raise
            except Exception:
                self.metrics["feature_errors"] += 1
                return {}
        try:
            return await handle(event) or {}
        except asyncio.CancelledError:
            raise
        except Exception:
            self.metrics["feature_errors"] += 1
            return {}

    async def submit(
        self, uid, text, *, context="", reply=None, audio=None, feature_kind="", privacy=None
    ):
        """Structured feature output uses the SAME generation/playback lifecycle."""
        if (
            not self.active
            or uid not in self.participants
            or self.busy()
            or (privacy is not None and self.privacy_epoch and self.privacy_epoch(uid) != privacy)
        ):
            return False
        self.current_user = uid
        self.generation += 1
        if privacy is None and self.privacy_epoch:
            privacy = self.privacy_epoch(uid)
        self.response_task = asyncio.create_task(
            self.answer(
                uid,
                text,
                self.generation,
                self.epochs[uid],
                feature_context=context,
                reply_override=reply,
                audio_override=audio,
                feature_kind=feature_kind,
                privacy=privacy,
            )
        )
        return True

    def consent(self, uid, enabled):
        if enabled:
            if (
                len(self.participants) >= self.limits.participants
                and uid not in self.participants
            ):
                raise ValueError("Participant limit reached")
            self.participants.add(uid)
            if hasattr(self.backend, "grant"):
                self.backend.grant(uid)
        else:
            self.participants.discard(uid)
            if self.feature_router:
                self.feature_router.revoke(uid)
            self.user_interrupt.pop(uid, None)
            self.welcome_until.pop(uid, None)
            self.delivered_at.pop(uid, None)
            if hasattr(self.backend, "revoke"):
                self.backend.revoke(uid)
            self.forget_speaker(uid)
            if uid == self.focus:
                self.focus, self.focus_until = None, 0

    def forget_speaker(self, uid):
        """Everything they have said so far goes: their call-transcript lines, speech queued or still being
        transcribed, their queued audio and an answer being prepared for them. Used when they leave and when their
        data is deleted (then they stay in the call, and what they say next is heard as usual; a line that was still
        being transcribed during the deletion used to come back and be answered)."""
        if self.pending_response_user == uid:
            self.clear_pending_response()
        owed = self.owed_warnings.pop(uid, None)
        if owed and not owed.done():
            owed.cancel()
        self.forget_lines(uid)
        self.epochs[uid] += 1
        self.segmenter.users.pop(uid, None)
        # Drop their queued PCM (bounded, safest for revoked/rejoined IDs). Everyone else's stays: a departure
        # used to erase the last moments of whoever was talking.
        frames = self.backend.frames
        if hasattr(frames, "mutex") and hasattr(frames, "queue"):
            with frames.mutex:  # the receive thread cannot add a frame halfway through
                kept = [frame for frame in frames.queue if frame[0] != uid]
                frames.queue.clear()
                frames.queue.extend(kept)
                frames.not_full.notify_all()
        else:
            while not frames.empty():
                with contextlib.suppress(queue.Empty):
                    frames.get_nowait()
        retained = []
        while not self.jobs.empty():
            job = self.jobs.get_nowait()
            if job.user_id != uid:
                retained.append(job)
        for job in retained:
            self.jobs.put_nowait(job)
        if uid == self.current_user:
            self.generation += 1
            if self.response_task:
                self.response_task.cancel()

    def keep_attention(self, uid):
        """After he speaks to someone they keep his attention a while: the focus, or a greeted newcomer's window."""
        now = time.monotonic()
        self.delivered_at[uid] = now  # a greeting's window opens only once it has been heard (integration.py)
        if self.focus == uid:
            self.focus_until = now + 90
        elif uid in self.welcome_until:
            self.welcome_until[uid] = now + 90

    def note_line(self, uid, text):
        """Something said aloud in the call (uid None: by him), for the next reply's context."""
        text = " ".join((text or "").split())[:300]
        if text and not discloses_credential(text):
            self.prune_call_log()
            self.call_log.append((time.monotonic(), uid, text))
            if uid is None:
                self._call_meta.append((0, None))
            else:
                self._call_meta.append((self.epochs[uid], self._privacy_epoch_of(uid)))

    def welcome(self, uid, seconds=30, greeted=True):
        """Someone just joined (greeted: his greeting to them was delivered). They used to take over the
        conversation: the person he was talking with had to say his name again while a silent newcomer did not.
        While someone else has his attention, only a newcomer he actually greeted may answer without his name."""
        now = time.monotonic()
        if self.focus not in (None, uid) and now < self.focus_until:
            if greeted:
                self.welcome_until[uid] = now + seconds
        else:
            self.focus, self.focus_until = uid, now + 90

    def forget_lines(self, uid):
        """What someone said aloud leaves the call transcript (they left, or asked for their data to go)."""
        if len(self._call_meta) == len(self.call_log):
            kept_log, kept_meta = [], []
            for line, meta in zip(self.call_log, self._call_meta):
                if line[1] != uid:
                    kept_log.append(line)
                    kept_meta.append(meta)
            self.call_log = deque(kept_log, maxlen=self.call_log.maxlen)
            self._call_meta = deque(kept_meta, maxlen=self.call_log.maxlen)
        else:
            self.call_log = deque((line for line in self.call_log if line[1] != uid), maxlen=self.call_log.maxlen)
            self._call_meta.clear()
        self._transcript_snapshots = {
            key: info
            for key, info in self._transcript_snapshots.items()
            if uid not in info["contributors"] and info["answering_uid"] != uid
        }

    def queued_from(self, uid):
        """Whether a turn from this speaker is waiting to be transcribed (the queue keeps its order)."""
        jobs = []
        while not self.jobs.empty():
            jobs.append(self.jobs.get_nowait())
        for job in jobs:
            self.jobs.put_nowait(job)
        return any(job.user_id == uid for job in jobs)

    def prune_call_log(self):
        """Forget lines older than the transcript window: three minutes is how long they are kept, not only shown."""
        now = time.monotonic()
        aligned = len(self._call_meta) == len(self.call_log)
        while self.call_log and now - self.call_log[0][0] > CALL_WINDOW_S:
            self.call_log.popleft()
            if aligned and self._call_meta:
                self._call_meta.popleft()
        if self._transcript_snapshots:
            self._transcript_snapshots = {
                key: info
                for key, info in self._transcript_snapshots.items()
                if now - info["oldest_ts"] <= CALL_WINDOW_S
            }

    def call_transcript_snapshot(self, answering=None):
        """Build the call transcript along with each contributing speaker's session and privacy epochs."""
        self.prune_call_log()  # what is left is within the window
        entries = list(self.call_log)
        aligned = len(self._call_meta) == len(entries)
        metas = list(self._call_meta) if aligned else [None] * len(entries)
        if answering:
            said = " ".join((answering[1] or "").split())[:300]
            for index in range(len(entries) - 1, -1, -1):
                if entries[index][1] == answering[0] and entries[index][2] == said:
                    del entries[index]
                    del metas[index]
                    break
        privacy = self._privacy()
        lines, contributors = [], set()
        oldest_ts = None
        for (ts, uid, text), meta in zip(entries, metas):
            if uid is None:
                who = f"{self.name.capitalize()} (you)"
            else:
                if privacy is not None and privacy.deleting(uid):
                    continue
                if meta is not None:
                    line_spk_epoch, line_p_epoch = meta
                    if self.epochs[uid] != line_spk_epoch:
                        continue
                    if line_p_epoch is not None and self._privacy_epoch_of(uid) != line_p_epoch:
                        continue
                contributors.add(uid)
                try:
                    who = (self.name_of(uid) if self.name_of else "") or "Someone"
                except Exception:
                    who = "Someone"
            if oldest_ts is None or ts < oldest_ts:
                oldest_ts = ts
            lines.append(f"{_plain(who)}: {_plain(text)}")
        snapshot = self._contributor_snapshot(contributors)
        if not lines:
            return "", snapshot
        transcript = (
            "CALL_TRANSCRIPT_BEGIN (said aloud in this voice call, oldest first)\n"
            + "\n".join(lines) + "\nCALL_TRANSCRIPT_END"
        )
        digest = _transcript_digest(transcript)
        if len(self._transcript_snapshots) >= 8 and digest not in self._transcript_snapshots:
            self._transcript_snapshots.pop(next(iter(self._transcript_snapshots)), None)
        self._transcript_snapshots[digest] = {
            "contributors": snapshot,
            "answering_uid": answering[0] if answering else None,
            "oldest_ts": time.monotonic() if oldest_ts is None else oldest_ts,
        }
        return transcript, snapshot

    def call_transcript(self, answering=None):
        """The last few minutes of the call, oldest first, labelled by speaker ("" if nothing was said).

        ``answering`` (uid, text) leaves out the line being answered: it follows the transcript as the message.
        """
        return self.call_transcript_snapshot(answering=answering)[0]

    def echo_of_own_words(self, normalized, started, ended=None):
        """Someone's microphone picking up the bot's own voice from their loudspeaker.

        An exact repeat of a recent line always counts. Whisper seldom writes echo exactly as the line was written,
        and one stretch of echo often runs across two lines, so an utterance that began while the bot was speaking
        and is almost word for word what it just said counts too. Answering that made the bot talk to itself.

        started, ended: when their audio began and ended (ended None: until now). A line's echo can only be in audio
        heard while it played, or in the ECHO_TAIL_S after it stopped. A transcript can come in after he has begun
        his next line: what they said before that line began is not its echo.
        """
        if not normalized:
            return False
        until = time.monotonic() if ended is None else ended

        def heard_with(line, tail):
            # their audio overlaps any remembered playback of that line, or the `tail` seconds after it stopped;
            # a line without its own times is judged by the last line's
            intervals = self.said_intervals.get(line)
            if not intervals:
                if line in self.said_at:
                    intervals = (self.said_at[line],)
                else:
                    return self.state == State.BOT_SPEAKING or started <= self.spoke_until + tail
            return any(
                began <= until and (stopped is None or started <= stopped + tail)
                for began, stopped in intervals
            )

        # An exact repeat counts while he speaks it or just after; someone saying his words five minutes later is
        # talking, not his loudspeaker echo.
        if normalized in self.recent_outputs and heard_with(normalized, ECHO_TAIL_S):
            return True
        heard = normalized.split()
        # The loose match counts only for audio heard while he spoke, and only against the lines playing then: a line
        # that had stopped just before they began used to count too.
        said = " ".join(line for line in self.recent_outputs if heard_with(line, 0)).split()
        if len(heard) < 4 or not said:
            return False
        matcher = SequenceMatcher(None, heard, said, autojunk=False)
        return sum(block.size for block in matcher.get_matching_blocks()) >= 0.8 * len(heard)

    def remember_said(self, line, began, ended):
        """A line of his own, kept a short while to recognize its echo, with when each occurrence played."""
        self.recent_outputs.append(line)
        times = self.said_intervals.get(line)
        if times is None:
            times = self.said_intervals[line] = deque(maxlen=self.recent_outputs.maxlen)
        times.append((began, ended))
        self.said_at[line] = (began, ended)
        for old in [key for key in self.said_intervals if key not in self.recent_outputs]:
            del self.said_intervals[old]
        for old in [key for key in self.said_at if key not in self.recent_outputs]:
            del self.said_at[old]

    def leave_after_failure(self, category):
        """Hand a session that can no longer hear back to the integration, which leaves the channel and says so.
        It used to stay connected and deaf, unable to hear even a spoken "leave", until someone typed !leave."""
        if self.on_failed is None or self.leave_requested:
            return
        self.leave_requested = True
        self.decision("left_after_failure", 0)
        self.leave_task = asyncio.create_task(self.on_failed(category))

    async def start(self):
        self.active, self.state = True, State.LISTENING
        self.workers = [
            asyncio.create_task(self.receive_loop()),
            asyncio.create_task(self.transcribe_loop()),
            asyncio.create_task(self.prepare_reactions()),
        ]

    async def prepare_reactions(self):
        """Make the interruption reactions ahead of time, one at a time while nothing else is being voiced.

        They were made only at the moment he was cut off, so the reaction waited for speech synthesis (up to 5 s).
        Without a prepared clip (too early, or synthesis failed) it is still made on the spot, as before.
        """
        await asyncio.sleep(_REACTION_WARMUP_S)
        for line in _INTERRUPTION_LINES:
            while self.active and (self.busy() or self.state != State.LISTENING):
                await asyncio.sleep(0.5)
            if not self.active:
                return
            try:
                audio = await asyncio.wait_for(
                    self.provider(
                        "tts",
                        lambda: self.synthesize(self.initiator, line, still=lambda: self.active),
                        lambda: self.active,
                    ),
                    20,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                return
            if audio:
                self.reaction_audio[line] = audio

    async def failure(self, category):
        self.metrics[category] += 1
        if category not in self.reported_failures:
            self.reported_failures.add(category)
            with contextlib.suppress(Exception):
                await self.notify(category)

    def enqueue(self, utterance):
        uid = utterance.user_id
        if uid not in self.participants:
            return
        utterance.epoch = self.epochs[uid]
        privacy = self._privacy()
        if utterance.privacy_epoch is None:
            utterance.privacy_epoch = self._privacy_epoch_of(uid)
        if privacy is not None and privacy.deleting(uid):
            utterance.during_deletion = True
        self.metrics["vad_segments"] += 1
        self.metrics["utterance_ms"] = round(len(utterance.pcm) / 32)
        if self.jobs.full():
            self.jobs.get_nowait()
            self.metrics["dropped_stale_jobs"] += 1
        self.jobs.put_nowait(utterance)

    async def speech(self, uid, sustained, started):
        self.last_speech = time.monotonic()
        if uid not in self.participants or sustained < self.limits.barge_ms:
            return
        mode = self.user_interrupt.get(uid, self.interrupt_mode)
        if mode == "NATURAL" and uid == self.listener():
            await self.interrupt(uid, started)

    async def receive_loop(self):
        try:
            while self.active:
                if self.backend.unhealthy():
                    self.state = State.RECOVERING
                    await self.backend.stop()
                    await self.cancel_response()
                    self.participants.clear()
                    self.segmenter.users.clear()
                    while not self.jobs.empty():
                        self.jobs.get_nowait()
                    await self.failure("receive_unhealthy")
                    # Explicit leave/start required; never silently restart consent.
                    self.active = False
                    self.leave_after_failure("receive_unhealthy")
                    return
                for _ in range(self.limits.frame_queue):
                    try:
                        frame = self.backend.frames.get_nowait()
                    except queue.Empty:
                        break
                    uid, pcm, stamp = frame[0], frame[1], frame[2]
                    if uid not in self.participants or time.monotonic() - stamp > 1:
                        continue
                    utterance, sustained = self.segmenter.feed(
                        uid, pcm, stamp, privacy=self._received_privacy(uid, frame)
                    )
                    if sustained >= self.limits.start_ms:
                        if not self.response_task or self.response_task.done():
                            self.state = State.USER_SPEAKING
                        await self.speech(
                            uid, sustained, stamp - max(0, sustained - 20) / 1000
                        )
                    if utterance:
                        self.enqueue(utterance)
                for utterance in self.segmenter.expire(time.monotonic()):
                    self.enqueue(utterance)
                self.prune_call_log()
                await asyncio.sleep(0.02)
        except asyncio.CancelledError:
            raise
        except Exception:
            self.state = State.RECOVERING
            await self.backend.stop()
            await self.cancel_response()
            await self.failure("receive_unhealthy")
            self.active = False
            self.leave_after_failure("receive_unhealthy")

    def relevant(self, uid, text):
        # An explicit handover releases this bot's follow-up focus: the other
        # character's name opening the sentence, or closing it after a comma
        # ("..., Wanderer?"), as speech recognition spells it too. Merely
        # discussing the other character ("Do you like Wanderer?") is not one.
        partner = names.partner_of(self.name)
        if names.addressed(text, partner) and not names.addressed(text, self.name):
            if uid == self.focus:
                self.focus, self.focus_until = None, 0
            return False
        addressed = names.mentions(text, self.name)
        interrupted = self.interruption and self.interruption["user_id"] == uid
        focused = uid == self.focus and time.monotonic() < self.focus_until
        welcomed = time.monotonic() < self.welcome_until.get(uid, 0)
        return bool(
            addressed
            or interrupted
            or self.mode == "ACTIVE_ROOM"
            or (self.mode == "CONVERSATION" and (focused or welcomed))
        )

    async def transcribe_loop(self):
        while self.active:
            if self.state == State.TRANSCRIBING and not self.busy() and self.jobs.empty():
                # A dropped turn ("yeah", silence, echo...) left him showing TRANSCRIBING, and the interruption
                # reactions are prepared only while he is LISTENING.
                self.state = State.LISTENING
            utterance = await self.jobs.get()
            uid, epoch = utterance.user_id, utterance.epoch
            privacy = self._privacy()
            if utterance.privacy_epoch is None:
                utterance.privacy_epoch = self._privacy_epoch_of(uid)
                if privacy is not None and privacy.deleting(uid):
                    utterance.during_deletion = True
            privacy_before = utterance.privacy_epoch
            during_deletion = bool(getattr(utterance, "during_deletion", False))

            def utterance_still():
                if not self.active or uid not in self.participants or epoch != self.epochs[uid]:
                    return False
                if privacy_before is not None and self._privacy_epoch_of(uid) != privacy_before:
                    return False
                return True

            def feature_still():
                return utterance_still() and (privacy is None or not privacy.deleting(uid))

            if (
                self.leave_requested
                or not utterance_still()
                or time.monotonic() - utterance.ended > self.limits.stale_seconds
            ):
                self.metrics["dropped_stale_jobs"] += 1
                self.decision("discarded_before_stt", uid)
                utterance.pcm = b""
                continue
            started = time.monotonic()
            self.metrics["stt_queue_wait_ms"] = max(0, round((started - utterance.ended) * 1000))
            self.metrics["speech_to_stt_ms"] = max(0, round((started - utterance.started) * 1000))
            if not self.response_task or self.response_task.done():
                self.state = State.TRANSCRIBING
            try:
                text = await asyncio.wait_for(self._transcribe_pcm(utterance.pcm, utterance_still), 12)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.decision("transcription_failed", uid)
                # Counted by reason for !voice diagnostics (stt_http_429, stt_http_401, stt_timeout, stt_network...);
                # every failure used to look the same. Fixed category names only, never exception text.
                reason = str(exc)
                if not re.fullmatch(r"stt_[a-z0-9_]{1,40}", reason):
                    reason = "stt_" + re.sub(r"[^a-z0-9]+", "_", type(exc).__name__.lower())[:30]
                self.metrics[reason] += 1
                await self.failure("stt_unavailable")
                # Failing for over a minute, five times or more (no key, quota used up, provider down): he cannot
                # hear, so he leaves. A burst of rate-limit errors that clears within the minute is not a reason.
                self.stt_failures += 1
                self.stt_failing_since = self.stt_failing_since or time.monotonic()
                if self.stt_failures >= 5 and time.monotonic() - self.stt_failing_since >= 60:
                    self.leave_after_failure("stt_unavailable")
                self.state = State.LISTENING
                continue
            finally:
                utterance.pcm = b""
            if not utterance_still():
                self.metrics["dropped_stale_jobs"] += 1
                self.decision("discarded_after_stt", uid)
                if not self.busy() and not self.segmenter.speaking():
                    self.state = State.LISTENING
                continue
            self.metrics["stt_latency_ms"] = round((time.monotonic() - started) * 1000)
            self.stt_failures, self.stt_failing_since = 0, 0.0
            if not text.strip():
                self.metrics["empty_transcripts"] += 1
                self.decision("discarded_empty_transcript", uid)
                continue
            if is_phantom(text):
                # "Thank you.", "Thanks for watching!": what Whisper writes for silence or noise
                self.metrics["phantom_transcripts"] += 1
                self.decision("discarded_phantom_transcript", uid)
                continue
            self.metrics["stt_success"] += 1
            self.events.append(
                {"type": "stt_complete", "at": time.monotonic(), "speaker_id": uid}
            )
            # Acoustic echo from a participant's loudspeaker is still human-attributed.
            normalized = re.sub(r"\W+", " ", text.lower()).strip()
            # their speech, not the silence after it that closed the segment, is what can overlap his line
            voiced = utterance.ended if getattr(utterance, "last_voiced", None) is None else utterance.last_voiced
            if self.echo_of_own_words(normalized, utterance.started, voiced):
                self.metrics["echo_dropped"] += 1
                self.decision("discarded_echo", uid)
                continue
            if self.leave_requested:
                continue
            mode = self.user_interrupt.get(uid, self.interrupt_mode)
            if mode == "KEYWORD":
                keyword = is_interrupt_keyword(text, self.name) and (
                    uid in (self.focus, self.listener()) or names_bot_in_opening(text, self.name)
                )
                # Talking over him with real words stops him too: only the person he is answering, only while he
                # is voicing a reply (not while he is still thinking, so a follow-up does not cancel his answer).
                # Noise gives no words, his own voice from a loudspeaker was dropped above as echo, and
                # "yeah"/"okay" are a listener's acknowledgements. It used to take one of a few exact words.
                talked_over = (
                    not keyword
                    and uid == self.listener()
                    and (self.state == State.BOT_SPEAKING or 0 < self.completed < self.total)
                    and talks_over(text)
                )
                if keyword or talked_over:
                    self.decision("interrupt_keyword_detected" if keyword else "interrupt_talked_over", uid)
                    if self.busy():
                        self.metrics["interrupt_attempted"] += 1
                        await self.interrupt(uid, utterance.started)
                    else:
                        self.decision("interrupt_arrived_after_playback", uid)
                elif self.busy():
                    self.decision("interrupt_keyword_missed", uid)
            unfinished = unfinished_sentence(text)
            cue = bool(_CONTINUATION_CUE.search(text))
            continuing = unfinished or cue or uid in self.segmenter.speaking()
            # Wait through overlapping humans/continuation pauses before replying.
            while self.active and self.segmenter.speaking():
                await asyncio.sleep(0.05)
                if time.monotonic() - utterance.ended > self.limits.stale_seconds:
                    break
            if time.monotonic() - utterance.ended > self.limits.stale_seconds:
                self.metrics["dropped_stale_jobs"] += 1
                self.decision("discarded_after_speech_wait", uid)
                continue
            if unfinished or cue:
                # "I thought the answer was..." and a pause: a sentence closes 600 ms after Discord stops sending,
                # so a thinking pause can split one. Give the same speaker a moment to go on before answering half
                # a sentence; their next words are joined below. A cue word alone gets its old short wait.
                if unfinished:
                    self.metrics["unfinished_waits"] += 1
                    deadline = utterance.ended + CONTINUATION_WINDOW_S
                else:
                    deadline = time.monotonic() + CUE_WAIT_S
                # Only this speaker's next words end the wait: someone else talking in the pause is not the rest
                # of the sentence (their turn stays queued).
                while self.active and not self.queued_from(uid) and time.monotonic() < deadline:
                    if uid in self.segmenter.speaking():
                        while (
                            self.active
                            and uid in self.segmenter.speaking()
                            and time.monotonic() - utterance.ended <= self.limits.stale_seconds
                        ):
                            await asyncio.sleep(0.05)
                        break
                    await asyncio.sleep(0.05)
            # One bounded same-speaker continuation. Other speakers retain their
            # own jobs; their audio/text is never merged into this user's turn.
            if continuing and not self.jobs.empty():
                queued = []
                follow = None
                while not self.jobs.empty():
                    job = self.jobs.get_nowait()
                    if (
                        follow is None
                        and job.user_id == uid
                        and job.epoch == epoch
                        and job.started - utterance.ended <= 2
                    ):
                        follow = job
                    else:
                        queued.append(job)
                for job in queued:
                    self.jobs.put_nowait(job)
                if follow:
                    if getattr(follow, "during_deletion", False):
                        during_deletion = True
                    follow_privacy = getattr(follow, "privacy_epoch", None)
                    if (
                        utterance_still()
                        and (follow_privacy is None or privacy_before is None or follow_privacy == privacy_before)
                    ):
                        try:
                            more = await asyncio.wait_for(
                                self._transcribe_pcm(follow.pcm, utterance_still), 12
                            )
                            if utterance_still():
                                text = (text + " " + more).strip()[:4000]
                        except asyncio.CancelledError:
                            raise
                        except Exception:
                            await self.failure("stt_unavailable")
                        finally:
                            follow.pcm = b""
                    else:
                        follow.pcm = b""
            # Route the FINAL same-speaker text, never a partial sentence whose
            # continuation may be urgent/sensitive. No feature repeats STT.
            if not utterance_still():
                continue
            spoken_leave = bool(self.on_spoken_leave and is_spoken_leave_command(text, self.name))
            if (during_deletion or not feature_still()) and not (spoken_leave and not discloses_credential(text)):
                # Speech affected by their deletion goes no further, not even to prompt a warning (which was spoken
                # and saved after the wipe); only a spoken leave is still obeyed.
                self.metrics["dropped_stale_jobs"] += 1
                self.decision("discarded_during_deletion" if during_deletion else "discarded_after_privacy_check", uid)
                if not self.busy() and not self.segmenter.speaking():
                    self.state = State.LISTENING
                continue
            # While their deletion is unfinished (failed and queued, not only running), nothing they say is acted on,
            # a credential warning included (it was spoken, and went into the transcript and features); only a
            # spoken leave is still obeyed, also if the lookup fails.
            if self.deletion_pending and not (spoken_leave and not discloses_credential(text)):
                try:
                    pending = bool(await self.deletion_pending(uid))
                except asyncio.CancelledError:
                    raise
                except Exception:
                    # Fail closed without killing the transcription worker; leave after repeated failures
                    # so the session never sits connected and deaf.
                    self.privacy_check_failures += 1
                    self.decision("privacy_check_failed", uid)
                    await self.failure("privacy_check_unavailable")
                    if self.privacy_check_failures >= 3:
                        self.leave_after_failure("privacy_check_unavailable")
                    if not self.busy() and not self.segmenter.speaking():
                        self.state = State.LISTENING
                    continue
                self.privacy_check_failures = 0
                if pending:
                    self.decision("discarded_deletion_pending", uid)
                    if not self.busy() and not self.segmenter.speaking():
                        self.state = State.LISTENING
                    continue
            if discloses_credential(text):
                # As in text chat: a credential said aloud never reaches the model, the call transcript or a
                # feature. If it was said to him, he says so instead of answering.
                self.metrics["credentials_withheld"] += 1
                self.decision("credential_withheld", uid)
                if self.relevant(uid, text):
                    # said after his current reply if he is busy (it used to be skipped), in a place of its own: in
                    # the one pending slot, a question someone asked next took its place. It waits however long
                    # that reply runs (ended None): as a pending answer it went stale after 15 seconds, unsaid.
                    plan = {"reply": CREDENTIAL_WARNING}
                    if self.busy():
                        owed = self.owed_warnings.get(uid)
                        if not owed or owed.done():
                            owed = asyncio.create_task(
                                self.dispatch_response(uid, "", epoch, None, plan, privacy=privacy_before)
                            )
                            self.owed_warnings[uid] = owed
                            owed.add_done_callback(
                                lambda done, uid=uid: self.owed_warnings.get(uid) is done
                                and self.owed_warnings.pop(uid, None)
                            )
                    else:
                        await self.dispatch_response(uid, "", epoch, utterance.ended, plan, privacy=privacy_before)
                continue
            if self.on_spoken_leave and is_spoken_leave_command(text, self.name):
                self.leave_requested = True
                self.decision("spoken_leave_requested", uid)
                self.leave_task = asyncio.create_task(self.on_spoken_leave(uid))
                continue
            if during_deletion or not feature_still():
                self.metrics["dropped_stale_jobs"] += 1
                self.decision("discarded_during_deletion" if during_deletion else "discarded_after_privacy_check", uid)
                if not self.busy() and not self.segmenter.speaking():
                    self.state = State.LISTENING
                continue
            if not feature_still():
                self.metrics["dropped_stale_jobs"] += 1
                self.decision("discarded_after_privacy_check", uid)
                if not self.busy() and not self.segmenter.speaking():
                    self.state = State.LISTENING
                continue
            # The finished line goes into the call transcript once, a joined continuation included.
            self.note_line(uid, text)
            if self.busy() and asks_to_go_on(text):
                # "Keep going" while he is answering: he goes on, and it is no new question to answer after.
                self.decision("asked_to_go_on", uid)
                continue
            plan = await self.feature_event(
                "utterance_completed",
                uid,
                text,
                privacy_epoch=privacy_before,
                still=feature_still,
            )
            if not feature_still():
                self.metrics["dropped_stale_jobs"] += 1
                self.decision("discarded_after_privacy_check", uid)
                if not self.busy() and not self.segmenter.speaking():
                    self.state = State.LISTENING
                continue
            if (
                is_backchannel(text)
                and not plan.get("reply")
                and not plan.get("force_reply")
                and not plan.get("context")
                and not self.last_spoken.rstrip().endswith("?")
            ):
                # "Okay." / "Yes." after a statement used to get a whole new speech each time.
                self.decision("discarded_backchannel", uid)
                continue
            if (
                not self.relevant(uid, text)
                and "reply" not in plan
                and not plan.get("force_reply")
            ):
                self.decision("discarded_not_addressed", uid)
                if not self.busy() and not self.segmenter.speaking():
                    self.state = State.LISTENING
                continue
            # Never wait for playback inside the STT worker: the next utterance
            # may be a stop command. Keep only the latest bounded pending reply.
            self.clear_pending_response()
            if self.busy():
                self.metrics["deferred_responses"] += 1
                self.pending_response_user = uid
                self.pending_response_task = asyncio.create_task(
                    self.dispatch_response(
                        uid,
                        text,
                        epoch,
                        utterance.ended,
                        plan,
                        **({"privacy": privacy_before} if privacy_before is not None else {}),
                    )
                )
            else:
                await self.dispatch_response(
                    uid,
                    text,
                    epoch,
                    utterance.ended,
                    plan,
                    **({"privacy": privacy_before} if privacy_before is not None else {}),
                )

    async def dispatch_response(self, uid, text, epoch, ended, plan, *, privacy=None):
        """Answer once he is free. ended: when they stopped speaking, after which the answer goes stale; None for
        a warning he owes, which never does."""
        try:
            while self.active and self.busy():
                # asyncio.wait does not cancel playback when this pending turn
                # is superseded/revoked. OFF mode therefore remains non-interrupting.
                remaining = None if ended is None else self.limits.stale_seconds - (time.monotonic() - ended)
                if remaining is not None and remaining <= 0:
                    self.decision("discarded_before_response", uid)
                    return
                await asyncio.wait({self.response_task}, timeout=remaining)
            if (
                not self.active
                or uid not in self.participants
                or epoch != self.epochs[uid]
                or (privacy is not None and self.privacy_epoch and self.privacy_epoch(uid) != privacy)
                or ended is not None and time.monotonic() - ended > self.limits.stale_seconds
            ):
                self.decision("discarded_before_response", uid)
                return
            now = time.monotonic()
            if self.focus not in (None, uid) and now < self.focus_until and now < self.welcome_until.get(uid, 0):
                # answering someone he just greeted: they stay in the conversation, and so does the person he
                # was talking with (the newcomer used to get the floor alone)
                self.welcome_until[uid] = now + 90
            else:
                self.focus, self.focus_until = uid, now + 90
            self.decision("response_scheduled", uid)
            self.current_user = uid
            self.generation += 1
            if privacy is None and self.privacy_epoch:
                privacy = self.privacy_epoch(uid)
            self.response_task = asyncio.create_task(
                self.answer(
                    uid,
                    text,
                    self.generation,
                    epoch,
                    feature_context=plan.get("context", ""),
                    reply_override=plan.get("reply"),
                    feature_kind=plan.get("feature", ""),
                    privacy=privacy,
                )
            )
        finally:
            if self.pending_response_task is asyncio.current_task():
                self.pending_response_task = self.pending_response_user = None

    def current(self, generation, uid, epoch, privacy=None):
        if not (
            self.active
            and generation == self.generation
            and uid in self.participants
            and epoch == self.epochs[uid]
        ):
            return False
        if privacy is not None:
            coord = self._privacy()
            if coord is not None and (coord.deleting(uid) or coord.write_epoch(uid) != privacy):
                return False
            if self.privacy_epoch is not None and self.privacy_epoch(uid) != privacy:
                return False
        return True

    async def provider(self, kind, call, current=None):
        # Canceled SDK executor work may run on. Keep its slot occupied until it
        # finishes: at most one outstanding provider job/type, never a task storm.
        lock = self.provider_slots[kind]
        await asyncio.wait_for(lock.acquire(), self.limits.stale_seconds)

        async def run():
            try:
                # current: whether what the call is for still is, checked right before it is made, once the slot is
                # free (an earlier job may have held it while their data deletion started); None when it no longer is
                if current is not None and not current():
                    return None
                return await call()
            finally:
                lock.release()

        task = asyncio.create_task(run())
        self.providers.add(task)

        def finished(t):
            self.providers.discard(t)
            if not t.cancelled():
                t.exception()  # retrieve errors from abandoned/stale jobs

        task.add_done_callback(finished)
        return await asyncio.wait_for(asyncio.shield(task), 90)

    async def _speak_interruption_acknowledgement(self, uid, generation, epoch, start, line, privacy=None):
        """Play the brief reaction while the full answer is being generated."""
        ack_live = lambda: self.current(generation, uid, epoch, privacy)
        if not ack_live():
            return False
        self.state = State.SYNTHESIZING
        audio = self.reaction_audio.get(line) or await asyncio.wait_for(
            self.provider(
                "tts", lambda: self.synthesize(uid, line, still=ack_live), ack_live
            ),
            _INTERRUPT_ACK_TTS_TIMEOUT,
        )
        if not ack_live():
            return False
        if not audio:
            raise RuntimeError("tts_unavailable")
        self.state = State.BOT_SPEAKING
        self.metrics["first_audio_ms"] = round((time.monotonic() - start) * 1000)
        self._acknowledgement_playing = True
        began = time.monotonic()  # when it played, for its echo
        try:
            delivered = await asyncio.wait_for(
                self.playback.play(audio), _INTERRUPT_ACK_PLAYBACK_TIMEOUT
            )
        finally:
            self._acknowledgement_playing = False
        if not delivered or not ack_live():
            self.decision("playback_not_delivered", uid)
            return False
        self.completed += 1
        self.total += 1
        self.metrics["interrupt_ack_playback_completed"] += 1
        self.metrics["spoken_chunks"] += 1
        self.decision("playback_completed", uid)
        self.spoke_until = time.monotonic()
        self.remember_said(re.sub(r"\W+", " ", line.lower()).strip(), began, self.spoke_until)
        self.note_line(None, line)
        self.keep_attention(uid)
        await self.remember(uid, line, privacy_epoch=privacy, still=ack_live)
        if not ack_live():
            return False
        await self.feature_event(
            "bot_spoken", uid, line, {"duo": False}, privacy_epoch=privacy, still=ack_live,
        )
        return True

    async def answer(
        self,
        uid,
        text,
        generation,
        epoch,
        *,
        feature_context="",
        reply_override=None,
        audio_override=None,
        feature_kind="",
        privacy=None,
    ):
        from .personality import urgent

        start = time.monotonic()
        # Their data deletion epoch as this answer began, carried through its reply and its voicing: once a deletion
        # of their data starts, nothing made from what they said goes on to the reply generator or the voice
        # provider. The deletion's own voice step drops the answer only once the deletion gets there.
        if privacy is None and self.privacy_epoch:
            privacy = self.privacy_epoch(uid)

        def requester_live():
            return self.current(generation, uid, epoch, privacy)

        def speaker_live():
            if not (self.active and uid in self.participants and epoch == self.epochs[uid]):
                return False
            if privacy is not None:
                coord = self._privacy()
                if coord is not None and (coord.deleting(uid) or coord.write_epoch(uid) != privacy):
                    return False
                if self.privacy_epoch is not None and self.privacy_epoch(uid) != privacy:
                    return False
            return True

        self.completed, self.total = 0, 0
        # An ordinary generated reply gets the mood/story length and the spoken cap, also when it carries incidental
        # context (an interruption, a reminder that they once left mid-speech). Lines a feature supplies, features
        # with their own turn (duo handoffs, games) and urgent help are not shortened. A duo turn is known by its
        # context as well (as for "bot_spoken" below).
        ordinary = (
            reply_override is None
            and audio_override is None
            and not feature_kind
            and not (feature_context or "").startswith("STRUCTURED VOICE DUO:")
        )
        shaped = ordinary and not needs_full_answer(text)
        mode = "long"
        if shaped:
            if asks_for_length(text):
                mode = "story"
                self.metrics["story_replies"] += 1
            elif self.mood_of:
                try:
                    mood = await self.mood_of(uid)
                except Exception:
                    mood = 0
                short = random.random() < short_reply_odds(mood)
                mode = "short" if short else "long"
                self.metrics["short_replies" if short else "free_length_replies"] += 1
        length = {"short": SHORT_LENGTH, "long": FREE_LENGTH, "story": STORY_LENGTH}[mode]
        # The length and the call transcript go to the reply pipeline as arguments of their own: they used to be
        # written into this text and searched for again by marker, and a display name equal to a marker cut the
        # transcript short and left the rest of it, a deleted speaker's line included, in the extra context.
        prefix = "Voice conversation: output spoken dialogue only; no narration or stage directions. " + length
        suffix = " " + feature_context
        interrupted = bool(self.interruption and self.interruption["user_id"] == uid)
        acknowledge = False
        if interrupted:
            suffix += (
                " You were interrupted; only completed chunks were heard. Respond to the new utterance naturally. "
                "Do not treat it as a lasting grievance; genuine distress takes priority."
            )
            suffix += (
                f" Completed chunk fraction: {self.interruption['progress']:.2f}."
            )
            acknowledge = bool(
                self.interruption.get("was_speaking")
                and self.interruption.get("playback_stopped_at") is not None
                and reply_override is None
                and audio_override is None
                and not feature_kind
                and not urgent(text)
                and not needs_immediate_voice_help(text)
                and not re.search(r"\bin (?:immediate )?danger\b", text, re.I)
            )
            if acknowledge:
                suffix += (
                    " A brief spoken reaction to being cut off is being attempted before your answer. "
                    "Do not repeat it or comment on the interruption again; answer the new utterance."
                )
            self.interruption = None

        def build_context(transcript_text):
            return prefix + suffix  # the transcript itself is passed separately (transcript=)

        transcript_digests = set()
        if reply_override is None and audio_override is None:
            transcript, contributors = self.call_transcript_snapshot(answering=(uid, text))
            if transcript:
                transcript_digests.add(_transcript_digest(transcript))
        else:
            transcript, contributors = "", {}
        used_contributors = dict(contributors)
        context = build_context(transcript)

        def record_contributors(fresh):
            nonlocal used_contributors
            used_contributors = dict(fresh)

        def answer_live():
            return requester_live() and self._contributors_current(used_contributors)

        async def call_respond():
            nonlocal transcript, contributors, used_contributors, context
            if not requester_live():
                return None
            if not self._contributors_current(used_contributors):
                transcript, contributors = self.call_transcript_snapshot(answering=(uid, text))
                used_contributors = dict(contributors)
                if transcript:
                    transcript_digests.add(_transcript_digest(transcript))
                context = build_context(transcript)
            return await self.respond(
                uid, text, context, still=speaker_live, on_contributors=record_contributors,
                transcript=transcript, voice_length=mode,
            )

        reply_task = upcoming = None
        try:
            if feature_kind and (
                not self.feature_router
                or not await self.feature_router.permit(uid, feature_kind)
            ):
                return
            if not requester_live():
                self.metrics["dropped_stale_jobs"] += 1
                return
            if audio_override is not None:
                if requester_live():
                    self.state = State.BOT_SPEAKING
                    await asyncio.wait_for(self.playback.play(audio_override), 2.5)
                return
            self.state = State.THINKING
            tick = time.monotonic()
            if acknowledge:
                line = random.choice(_INTERRUPTION_LINES)
                reply_task = asyncio.create_task(
                    self.provider("llm", call_respond, requester_live)
                )
                self.metrics["interrupt_ack_attempted"] += 1
                try:
                    acknowledged = await self._speak_interruption_acknowledgement(
                        uid, generation, epoch, start, line, privacy
                    )
                except asyncio.CancelledError:
                    raise
                except Exception:
                    acknowledged = False
                    self.decision("interrupt_ack_unavailable", uid)
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(self.playback.stop(), 2)
                self.state = State.THINKING
                reply = await reply_task
                if acknowledged and reply and reply.strip().lower().startswith(line.lower()):
                    reply = reply.strip()[len(line):].lstrip()
                elif not acknowledged and reply and not re.search(
                    r"\b(interrupt(?:ed|ing)?|cut me off|cutting me off)\b", reply, re.I
                ):
                    # If fast TTS/playback failed, keep the old delayed wording
                    # rather than silently losing the requested reaction.
                    reply = f"{line} {reply}"
            else:
                reply = (
                    reply_override
                    if reply_override is not None
                    else await self.provider("llm", call_respond, requester_live)
                )
            self.metrics["response_latency_ms"] = round(
                (time.monotonic() - tick) * 1000
            )
            if not answer_live():
                self.metrics["dropped_stale_jobs"] += 1
                return
            spoken = speakable(_MEMORY_LABEL.sub("", reply or ""))
            if shaped:
                spoken = cap_spoken(spoken, SPOKEN_LIMITS[mode])
            pieces = spoken_pieces(spoken[:12000])
            if not pieces:
                self.decision("empty_response", uid)
            self.total = self.completed + len(pieces)

            def voice(part):
                return asyncio.ensure_future(
                    self.provider(
                        "tts",
                        lambda: self.synthesize(uid, part, still=answer_live),
                        answer_live,
                    )
                )

            # Each piece used to be sent for synthesis only after the one before had finished playing, so he
            # went quiet between pieces. The next piece is now made while the current one plays.
            for index, part in enumerate(pieces):
                if not answer_live():
                    return
                self.state = State.SYNTHESIZING
                tick = time.monotonic()
                audio, upcoming = await (upcoming or voice(part)), None
                # how long he waited, silent, for this piece
                self.metrics["tts_latency_ms"] = round((time.monotonic() - tick) * 1000)
                if not answer_live():
                    self.metrics["dropped_stale_jobs"] += 1
                    return
                if feature_kind and not await self.feature_router.permit(
                    uid, feature_kind
                ):
                    return
                if not answer_live():
                    self.metrics["dropped_stale_jobs"] += 1
                    return
                if not audio:
                    raise RuntimeError("tts_unavailable")
                if index + 1 < len(pieces):
                    upcoming = voice(pieces[index + 1])
                self.state = State.BOT_SPEAKING
                if not self.completed:
                    self.metrics["first_audio_ms"] = round(
                        (time.monotonic() - start) * 1000
                    )
                said = re.sub(r"\W+", " ", part.lower()).strip()
                before = list(self.said_intervals.get(said, ()))
                began = time.monotonic()
                self.remember_said(said, began, None)  # before playback: his echo can arrive while he speaks
                self.last_spoken = part
                played = True
                try:
                    if reply_override is not None:
                        delivered = await asyncio.wait_for(self.playback.play(audio), 12)
                    else:
                        delivered = await self.playback.play(audio)
                except asyncio.TimeoutError:
                    raise  # it was playing: its echo may still come
                except Exception:
                    # playback never started (no audio, or Discord refused it), so this line can never come back as
                    # his echo; only "playback unavailable" used to be caught
                    played = False
                    with contextlib.suppress(ValueError):
                        self.recent_outputs.remove(said)
                    if not before:
                        self.said_intervals.pop(said, None)
                        self.said_at.pop(said, None)
                    elif self.active:
                        if said not in self.recent_outputs:
                            self.recent_outputs.appendleft(said)
                        self.said_intervals[said] = deque(before, maxlen=self.recent_outputs.maxlen)
                        self.said_at[said] = before[-1]
                    raise
                finally:
                    if played:  # also when it was cut short
                        stopped = time.monotonic()
                        times = self.said_intervals.get(said)
                        if times:
                            times[-1] = (began, stopped)
                        self.said_at[said] = (began, stopped)
                audio = None
                self.spoke_until = time.monotonic()
                if not delivered or not answer_live():
                    self.decision("playback_not_delivered", uid)
                    return
                self.completed += 1
                self.note_line(None, part)
                self.keep_attention(uid)
                self.decision("playback_completed", uid)
                self.metrics["spoken_chunks"] += 1
                await self.remember(uid, part, privacy_epoch=privacy, still=answer_live)
                if not answer_live():
                    return
                await self.feature_event(
                    "bot_spoken",
                    uid,
                    part,
                    {"duo": feature_context.startswith("STRUCTURED VOICE DUO:")},
                    privacy_epoch=privacy,
                    still=answer_live,
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            if audio_override is not None or reply_override is not None:
                with contextlib.suppress(Exception):
                    await self.playback.stop()
            await self.failure("response_or_playback_unavailable")
        finally:
            for digest in transcript_digests:
                self._drop_transcript_snapshot(digest)
            if reply_task is not None:
                if not reply_task.done():
                    reply_task.cancel()
                await asyncio.gather(reply_task, return_exceptions=True)
            if upcoming is not None:
                upcoming.cancel()
                await asyncio.gather(upcoming, return_exceptions=True)
            if generation == self.generation and self.active:
                self.state = State.LISTENING

    async def interrupt(self, uid, speech_started):
        if self.leave_requested:
            return  # he is saying goodbye: let him finish the line, then he leaves
        if (
            uid not in self.participants
            or not self.response_task
            or self.response_task.done()
        ):
            return
        confirmed = time.monotonic()
        playing = self.state == State.BOT_SPEAKING
        voice_client = getattr(self.playback, "vc", None)
        if playing and voice_client is not None:
            with contextlib.suppress(Exception):
                playing = bool(voice_client.is_playing())
        # Cut off between two sentences (the next one still being voiced) is still being cut off mid-reply; the
        # reaction used to play only when audio happened to be coming out at that moment.
        mid_reply = 0 < self.completed < self.total
        was_speaking = (playing or mid_reply) and not self._acknowledgement_playing
        self.clear_pending_response()
        self.state = State.INTERRUPTING
        self.generation += 1
        self.response_task.cancel()
        stopped_at = time.monotonic()
        try:
            await self.playback.stop()
        except Exception:
            self.state = State.RECOVERING
            await self.failure("playback_stop_failed")
            return
        actually_stopped = time.monotonic()
        self.interruption = {
            "type": "voice_interrupted",
            "user_id": uid,
            "progress": self.completed / max(1, self.total),
            "was_speaking": was_speaking,
            "speech_detected_at": speech_started,
            "confirmed_at": confirmed,
            "stop_called_at": stopped_at,
            "playback_stopped_at": actually_stopped,
        }
        self.events.append(dict(self.interruption))
        await self.feature_event("bot_interrupted", uid, data=dict(self.interruption))
        self.metrics["cancelled_responses"] += 1
        self.metrics["detection_ms"] = round((confirmed - speech_started) * 1000)
        self.metrics["stop_call_ms"] = round((actually_stopped - stopped_at) * 1000)
        self.metrics["barge_in_ms"] = round((actually_stopped - speech_started) * 1000)
        self.state = State.LISTENING

    async def cancel_response(self):
        pending = self.clear_pending_response()
        if pending:
            await asyncio.gather(pending, return_exceptions=True)
        self.generation += 1
        if self.response_task:
            self.response_task.cancel()
        with contextlib.suppress(Exception):
            await self.playback.stop()
        if self.response_task:
            with contextlib.suppress(asyncio.CancelledError):
                await self.response_task

    async def stop(self):
        self.active = False
        self.call_log.clear()
        self._call_meta.clear()
        self._transcript_snapshots.clear()
        self.delivered_at.clear()
        for owed in self.owed_warnings.values():
            owed.cancel()
        self.owed_warnings.clear()
        leave_task = self.leave_task
        if leave_task and leave_task is not asyncio.current_task():
            leave_task.cancel()
        await self.feature_event("session_stopped")
        self.state = State.CANCELLED
        self.participants.clear()
        with contextlib.suppress(Exception):
            await self.backend.stop()
        await self.cancel_response()
        if leave_task and leave_task is not asyncio.current_task():
            await asyncio.gather(leave_task, return_exceptions=True)
        for task in self.workers:
            task.cancel()
        await asyncio.gather(*self.workers, return_exceptions=True)
        for task in self.providers:
            task.cancel()
        await asyncio.gather(*list(self.providers), return_exceptions=True)
        self.segmenter.users.clear()
        while not self.jobs.empty():
            self.jobs.get_nowait()
        self.interruption = None
        self.events.clear()
        self.recent_outputs.clear()
        self.said_at.clear()
        self.said_intervals.clear()
        self.state = State.IDLE

    def status(self):
        received = self.backend.metrics
        return {
            "state": self.state.value,
            "connected": bool(
                getattr(
                    getattr(self.backend, "vc", None), "is_connected", lambda: False
                )()
            ),
            "listening": self.active and self.backend.active,
            "receive_proven": bool(
                received["dave_frames"]
                and received["pcm_frames"]
                and self.metrics["stt_success"]
            ),
            "mode": self.mode,
            "interrupt": self.interrupt_mode,
            "participants": len(self.participants),
            "focused_users": int(self.focus in self.participants),
            "pending_audio": self.jobs.qsize(),
            "workers": [
                {
                    "name": name,
                    "running": not task.done(),
                    "failed": task.done()
                    and not task.cancelled()
                    and task.exception() is not None,
                }
                for name, task in zip(("receive", "transcribe"), self.workers)
            ],
            "metrics": dict(received) | dict(self.metrics) | dict(self.segmenter.metrics),
            "receiver": self.backend.health() if hasattr(self.backend, "health") else {},
        }
