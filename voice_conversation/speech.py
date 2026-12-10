"""Ephemeral per-speaker PCM segmentation and replaceable final STT."""

from __future__ import annotations

import asyncio
import audioop
import io
import os
import re
import time
import wave
from collections import Counter, deque
from dataclasses import dataclass, field
from typing import Protocol


@dataclass(frozen=True)
class Limits:
    start_ms: int = 120
    end_ms: int = 900
    minimum_ms: int = 240
    barge_ms: int = 320
    max_seconds: float = 12
    participants: int = 4
    frame_queue: int = 128
    stt_queue: int = 2
    stale_seconds: float = 15
    # A sentence ends once the last end_ms are mostly not speech (below this share of speech frames), not only
    # after end_ms of unbroken silence that background noise never allows.
    endpoint_ratio: float = 0.35
    # ...and only counts as speech if some 400 ms stretch of it is at least this dense; scattered noise frames are not.
    dense_ratio: float = 0.4
    # Once Discord stops sending someone's audio at all, they have stopped talking (its own voice detection already
    # waited): close the sentence after this gap instead of the full end_ms. It waited 900 ms before replying.
    # 0 means the default: 600 ms, or end_ms when that is set shorter (an existing VOICE_SPEECH_END_MS=450 must
    # keep working); only an explicit VOICE_PACKET_GAP_MS longer than end_ms is rejected.
    gap_ms: int = 0

    @classmethod
    def from_env(cls):
        return cls(
            start_ms=int(os.getenv("VOICE_SPEECH_START_MS", "120")),
            end_ms=int(os.getenv("VOICE_SPEECH_END_MS", "900")),
            minimum_ms=int(os.getenv("VOICE_SPEECH_MIN_MS", "240")),
            barge_ms=int(os.getenv("VOICE_BARGE_MS", "320")),
            max_seconds=float(os.getenv("VOICE_MAX_UTTERANCE_SECONDS", "12")),
            endpoint_ratio=float(os.getenv("VOICE_ENDPOINT_SPEECH_RATIO", "0.35")),
            dense_ratio=float(os.getenv("VOICE_MIN_SPEECH_DENSITY", "0.4")),
            gap_ms=int(os.getenv("VOICE_PACKET_GAP_MS") or 0),
        )

    def __post_init__(self):
        if not self.gap_ms:
            object.__setattr__(self, "gap_ms", min(600, self.end_ms))
        if not (60 <= self.start_ms <= self.minimum_ms <= 1000):
            raise ValueError("Invalid speech thresholds")
        if not (300 <= self.end_ms <= 2000 and 200 <= self.barge_ms <= 1500):
            raise ValueError("Invalid silence/barge thresholds")
        if not (2 <= self.max_seconds <= 20 and 1 <= self.participants <= 8):
            raise ValueError("Invalid voice bounds")
        if not (
            1 <= self.stt_queue <= 4
            and 16 <= self.frame_queue <= 256
            and 2 <= self.stale_seconds <= 30
        ):
            raise ValueError("Invalid queue bounds")
        if not (0.05 <= self.endpoint_ratio <= 0.8 and 0.1 <= self.dense_ratio <= 1):
            raise ValueError("Invalid speech density bounds")
        if not 200 <= self.gap_ms <= self.end_ms:
            raise ValueError("Invalid packet gap")


@dataclass
class Utterance:
    user_id: int
    pcm: bytes
    started: float
    ended: float
    epoch: int = 0
    # When their last voiced frame came in. ended is when the segment closed, up to the 600 ms packet gap later:
    # taken for the end of their speech, it made words they finished before he began a line count as its echo.
    last_voiced: float | None = None
    # Captured synchronously when accepted in Session.enqueue so speech recorded during a deletion or invalidated
    # before/during STT never enters the call transcript, features, or a backup STT retry.
    privacy_epoch: int | None = None
    during_deletion: bool = False


@dataclass
class Segment:
    pcm: bytearray = field(default_factory=bytearray)
    start: float = 0
    last: float = 0
    voiced: float = 0  # the last frame with speech in it
    speech_ms: int = 0
    silence_ms: int = 0
    run_ms: int = 0
    recent: deque = field(default_factory=lambda: deque(maxlen=45))  # speech flags of the last end_ms
    dense: deque = field(default_factory=lambda: deque(maxlen=20))   # the last 400 ms
    dense_best: int = 0                                              # most speech frames in any 400 ms so far
    privacy_epoch: int | None = None
    during_deletion: bool = False


class Segmenter:
    """Accept exactly 20ms/48k/stereo PCM; retain at most one bounded segment/user."""

    def __init__(self, limits=Limits(), vad=None, privacy_state=None):
        if vad is None:
            import webrtcvad

            vad = webrtcvad.Vad(2)
        self.vad, self.limits, self.users = vad, limits, {}
        self.privacy_state = privacy_state
        self.metrics = Counter()

    def feed(self, uid, pcm, now=None, privacy=None):
        now = time.monotonic() if now is None else now
        if len(pcm) != 3840:
            return None, 0
        mono = audioop.tomono(pcm, 2, 0.5, 0.5)
        mono, _ = audioop.ratecv(mono, 2, 1, 48000, 16000, None)
        speech = self.vad.is_speech(mono, 16000)
        self.metrics["vad_speech_frames" if speech else "vad_nonspeech_frames"] += 1
        s = self.users.get(uid)
        if s is None:
            if not speech or len(self.users) >= self.limits.participants:
                return None, 0
            s = self.users[uid] = Segment(start=now, recent=deque(maxlen=max(1, self.limits.end_ms // 20)))
        # privacy: (deletion epoch, deletion running) when this frame was received; else asked now
        if privacy is None and self.privacy_state is not None:
            privacy = self.privacy_state(uid)
        if privacy is not None:
            p_epoch, deleting = privacy
            if s.privacy_epoch is None:
                s.privacy_epoch = p_epoch
            elif p_epoch is not None and p_epoch != s.privacy_epoch:
                deleting = True  # a deletion happened while they were speaking
            if deleting:
                s.during_deletion = True
        s.last = now
        s.pcm.extend(mono)
        s.recent.append(speech)
        s.dense.append(speech)
        s.dense_best = max(s.dense_best, sum(s.dense))
        if speech:
            s.voiced = now
            s.speech_ms += 20
            s.run_ms += 20
            s.silence_ms = 0
        else:
            s.silence_ms += 20
            if s.silence_ms >= 60:
                s.run_ms = 0
        sustained = s.run_ms
        # A short VAD-negative gap can be a consonant or a quiet syllable.
        # Keep the bounded candidate until normal endpointing; minimum_ms still
        # rejects clicks/noise when the candidate finishes. run_ms above remains
        # consecutive speech, so pauses do not accidentally trigger natural barge-in.
        # Background noise (breathing, a fan, keys) makes the detector fire now and
        # then, so waiting for end_ms of unbroken silence kept every candidate open to
        # the max_seconds cap: noise went to STT as "speech", and a spoken "stop" was
        # only heard after he had finished. End once the last end_ms are mostly quiet.
        mostly_quiet = (
            len(s.recent) == s.recent.maxlen
            and sum(s.recent) < self.limits.endpoint_ratio * s.recent.maxlen
        )
        if s.silence_ms >= self.limits.end_ms or mostly_quiet or len(s.pcm) >= int(
            self.limits.max_seconds * 32000
        ):
            return self.finish(uid, now), sustained
        return None, sustained

    def finish(self, uid, now):
        s = self.users.pop(uid, None)
        if not s:
            return None
        if s.speech_ms < self.limits.minimum_ms:
            self.metrics["vad_short_segments_dropped"] += 1
            return None
        if s.dense_best < self.limits.dense_ratio * s.dense.maxlen:
            # enough detector hits in total, but never a dense stretch: scattered noise, not words
            self.metrics["vad_noise_segments_dropped"] += 1
            return None
        return Utterance(
            uid,
            bytes(s.pcm),
            s.start,
            now,
            last_voiced=s.voiced,
            privacy_epoch=s.privacy_epoch,
            during_deletion=s.during_deletion,
        )

    def speaking(self):
        """People in the middle of real speech: an open candidate with a dense stretch, not just noise frames.

        Waiting for "nobody is talking" used to wait on any open candidate, and with background noise one is
        almost always open, so replies were held back (up to the stale limit) and then dropped.
        """
        need = self.limits.dense_ratio * 20
        return {uid for uid, s in self.users.items() if s.dense_best >= need}

    def expire(self, now):
        return [
            u
            for uid, s in list(self.users.items())
            if (now - s.last) * 1000 >= self.limits.gap_ms
            for u in [self.finish(uid, now)]
            if u
        ]


# What Whisper writes for silence or noise (an audio-only model trained on subtitled video), never worth an answer.
_PHANTOM = re.compile(
    r"(?:thank you(?: (?:very|so) much)?(?: for (?:watching|listening))?|thanks(?: (?:for (?:watching|listening)|a lot))?"
    r"|(?:please )?(?:like and )?subscribe(?: to (?:my|the|our) channel)?|bye(?: bye)?|goodbye|you|so|uh|um|hmm+|mm+"
    r"|ah|oh|music|applause|laughter|silence|blank audio|no audio|inaudible"
    r"|(?:subtitles|captions|transcription|translation|translated|untertitel|sous titres|sottotitoli)(?: .*)?"
    r"|.*amara(?: org)?.*|ご視聴ありがとうございました|字幕.*)"
)


def is_phantom(text: str | None) -> bool:
    """True for empty text and for Whisper's stock silence/noise phrases ("Thank you.", "Thanks for watching!")."""
    t = re.sub(r"[\[\]()♪♫*~_\-]", " ", (text or "").lower())
    t = re.sub(r"[^\w.!?' ]+", " ", t)
    parts = [p.strip(" '.!?") for p in re.split(r"[.!?]+(?=\s|$)", t)]
    parts = [re.sub(r"\s+", " ", p) for p in parts if p.strip(" '.!?")]
    return all(_PHANTOM.fullmatch(p) for p in parts)


def heard_text(payload) -> str:
    """The words in a Whisper response, without what it makes up from silence or noise.

    With response_format=verbose_json every segment says how likely it is to be silence; a segment Whisper itself
    rates as probably silence (no_speech_prob > 0.6 with avg_logprob < -1, its own rule) or as a repetition loop
    (compression_ratio > 2.4) is dropped, and so is a whole result that is only a stock phrase.
    """
    if not isinstance(payload, dict):
        return ""
    segments = payload.get("segments")
    if isinstance(segments, list) and segments:
        kept = []
        for segment in segments:
            if not isinstance(segment, dict):
                continue
            try:
                no_speech = float(segment.get("no_speech_prob") or 0)
                logprob = float(segment.get("avg_logprob") or 0)
                compression = float(segment.get("compression_ratio") or 0)
            except (TypeError, ValueError):
                no_speech = logprob = compression = 0.0
            if (no_speech > 0.6 and logprob < -1.0) or compression > 2.4:
                continue
            kept.append(str(segment.get("text") or "").strip())
        text = " ".join(part for part in kept if part)
    else:
        text = payload.get("text", "")
        if not isinstance(text, str):
            return ""
    text = text.strip()[:2000]
    return "" if is_phantom(text) else text


class STTProvider(Protocol):
    supports_partials: bool

    async def transcribe(self, pcm: bytes, *, still=None) -> str: ...


async def read_body(content, limit):
    """The whole response body, refusing more than ``limit`` bytes. aiohttp hands a body over in pieces: one
    read() returned only the first piece, and a valid transcription failed to parse."""
    body = b""
    while True:
        piece = await content.read(limit + 1)
        if not piece:
            return body
        body += piece
        if len(body) > limit:
            raise ValueError("response too large")


class GroqSTT:
    """Final utterance STT, not a realtime/partial transcription API. No disk I/O."""

    supports_partials = False

    def __init__(self, key, backup_keys=()):
        self.key = key
        # The chat side already moves to the next configured Groq key on a rate limit; speech-to-text used only the
        # first one, so a busy key left him deaf ("voice diagnostic stt_unavailable").
        self.keys = [k for k in dict.fromkeys([key, *backup_keys]) if k]
        self._current = 0

    async def transcribe(self, pcm, *, still=None):
        if still is not None and not still():
            return ""
        if not self.key:
            raise RuntimeError("stt_not_configured")
        if not pcm or len(pcm) > 640000:
            return ""
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(16000)
            wav.writeframes(pcm)
        wav_bytes = buf.getvalue()
        keys = self.keys or [self.key]
        for attempt in range(len(keys)):
            if still is not None and not still():
                return ""
            index = (self._current + attempt) % len(keys)
            try:
                text = await self._request(wav_bytes, keys[index], still=still)
            except RuntimeError as exc:
                if str(exc) == "stt_http_429" and attempt + 1 < len(keys):
                    if still is not None and not still():
                        return ""
                    continue
                raise
            self._current = index
            return text
        raise RuntimeError("stt_http_429")

    async def _request(self, wav_bytes, key, *, still=None):
        import aiohttp

        if still is not None and not still():
            return ""
        form = aiohttp.FormData()
        form.add_field(
            "file", wav_bytes, filename="utterance.wav", content_type="audio/wav"
        )
        form.add_field("model", "whisper-large-v3-turbo")
        # verbose_json carries per-segment silence probabilities (see heard_text); temperature 0 avoids the
        # sampled retries that produce most invented text
        form.add_field("response_format", "verbose_json")
        form.add_field("temperature", "0")
        # Left to guess, Whisper "hears" noise as Russian or Icelandic ("Спасибо.", "Ég er stöð.") and he
        # answered it. VOICE_STT_LANGUAGE sets the spoken language (ISO 639-1; "auto" lets Whisper detect it).
        language = (os.getenv("VOICE_STT_LANGUAGE") or "en").strip().lower()
        if language != "auto":
            form.add_field("language", language)
        try:
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=10)
            ) as client:
                if still is not None and not still():
                    return ""
                async with client.post(
                    "https://api.groq.com/openai/v1/audio/transcriptions",
                    headers={"Authorization": "Bearer " + key},
                    data=form,
                ) as response:
                    if response.status != 200:
                        # the status says why: 429 rate limit or quota, 401/403 key, 5xx Groq itself
                        raise RuntimeError(f"stt_http_{int(response.status)}")
                    try:
                        raw = await read_body(response.content, 65536)
                    except ValueError:
                        raise RuntimeError("stt_response_too_large") from None
                    if still is not None and not still():
                        return ""
                    import json

                    return heard_text(json.loads(raw))
        except asyncio.TimeoutError:
            raise RuntimeError("stt_timeout") from None
        except aiohttp.ClientError:
            raise RuntimeError("stt_network") from None


# [text](link) keeps its text; a bare link goes, but not the full stop after it.
_MD_LINKS = re.compile(r"\[([^\]\n]+)\]\((?:https?://|www\.)(?:[^\s()]|\([^\s()]*\))*\)")  # Foo_(bar) links too
_URLS = re.compile(r"(?:https?://|www\.)[^\s()<>\[\]]*[^\s()<>\[\].,;:!?'\"]")
_DISCORD_TOKENS = re.compile(r"<(?:@[!&]?|#)\d+>|<a?:\w+:\d+>")
_BULLETS = re.compile(r"^[ \t]*[-*•][ \t]+", re.M)
_MARKUP = re.compile(r"\*\*|__|~~|\|\||`+|^\s*#{1,6}\s+|^[ \t]*[-*•][ \t]+", re.M)
# A number starting a line is a list marker only in a numbered list (numbered lines next to each other): "42. That
# is my answer." on its own, or above a few bullets, is speech.
_NUMBERED = re.compile(r"^[ \t]*\d{1,2}[.)][ \t]+")
_EMOJI = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\u200d\ufe0f]+")


def _strip_numbered_lists(text):
    lines = text.split("\n")
    content = [i for i, line in enumerate(lines) if line.strip()]   # blank lines do not break a list
    numbered = {i for i in content if _NUMBERED.match(lines[i])}
    for position, i in enumerate(content):
        neighbours = content[max(0, position - 1): position] + content[position + 1: position + 2]
        if i in numbered and any(j in numbered for j in neighbours):
            lines[i] = _NUMBERED.sub("", lines[i], count=1)
    return "\n".join(lines)


def speakable(text):
    """What text-to-speech should read: no links, Discord mentions or emoji codes, markdown, bullets or emoji."""
    text = _MD_LINKS.sub(r"\1", text or "")
    text = re.sub(r"\(\s*\)", "", _DISCORD_TOKENS.sub("", _URLS.sub("", text)))
    text = _strip_numbered_lists(text)
    text = re.sub(r"(?<=\d)\s*[*×]\s*(?=\d)", " times ", text)  # 2 * 3 is arithmetic, not emphasis
    text = _EMOJI.sub("", _MARKUP.sub("", text)).replace("*", "")
    return re.sub(r"\s+([.,;:!?])", r"\1", re.sub(r"\s+", " ", text)).strip()


# A sentence ends at . ! ? or … (a closing quote or bracket may follow), but not after a title like "Mr.".
_SENTENCE_END = re.compile(r"[.!?…]+[\"'”’)\]]*(?=\s|$)")
_ABBREVIATION = re.compile(r"\b(?:Mr|Mrs|Ms|Dr|St|Jr|Sr|Prof|Mt|vs|e\.g|i\.e)\.$", re.I)


def cap_spoken(text, limit):
    """At most ``limit`` characters: the last whole sentence that fits; else the last clause break; else a short whole
    sentence; else a word. Never ends on a title like "Mr."."""
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    ends = []
    for match in _SENTENCE_END.finditer(text):
        if match.end() > limit:
            break
        if not _ABBREVIATION.search(text[: match.end()].rstrip("\"'”’)]")):
            ends.append(match.end())
    if ends and ends[-1] >= limit * 0.3:
        return text[: ends[-1]].strip()
    head = text[: limit - 1]  # room for the full stop
    breaks = [match.start() for match in re.finditer(r"\s*(?:[,;:—–]|\s-\s)", head)]
    if breaks and breaks[-1] >= limit * 0.3:
        return _with_full_stop(head[: breaks[-1]], head)
    if ends:
        return text[: ends[-1]].strip()
    return _with_full_stop(head.rsplit(" ", 1)[0], head)


def _with_full_stop(cut, fallback):
    def tidy(part):
        return part.rstrip(",;:—–-(\"'“‘ ")

    cut = tidy(cut)
    while cut and _ABBREVIATION.search(cut):  # "...spoke with Mr." would sound finished
        cut = tidy(cut.rsplit(" ", 1)[0]) if " " in cut else ""
    cut = cut or tidy(fallback)
    return cut if cut.endswith((".", "!", "?", "…")) else cut + "."


def chunks(text, size=320):
    """Sentence-first chunks, with word boundaries for an oversized sentence."""
    result, current = [], ""
    for sentence in re.split(r"(?<=[.!?])\s+|\n+", text.strip()):
        for word in sentence.split():
            if current and len(current) + len(word) + 1 > size:
                result.append(current)
                current = ""
            current = (current + " " + word).strip()
        if len(current) >= 100:
            result.append(current)
            current = ""
    if current:
        result.append(current)
    return result


def spoken_pieces(text, opening=40, size=320):
    """chunks(), with the opening voiced on its own: the first sentence (or the first few, up to `opening`
    characters). He waited for a whole first chunk of 100 characters or more before saying anything; the pieces
    after the opening are made while it plays."""
    text = (text or "").strip()
    sentences = [part.strip() for part in re.split(r"(?<=[.!?])\s+|\n+", text) if part.strip()]
    head, count = "", 0
    for count, sentence in enumerate(sentences, 1):
        head = f"{head} {sentence}".strip()
        if len(head) >= opening:
            break
    if len(head) < opening or len(head) > size or count == len(sentences):
        return chunks(text, size)
    return [head] + chunks(" ".join(sentences[count:]), size)
