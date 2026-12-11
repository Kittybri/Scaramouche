"""Scaramouche's live voice, reviewed end to end (December 2026): faster turn-taking, no monologues, a sense of the
whole call, speech that reads well aloud, and speech-to-text that survives one rate-limited key."""

import asyncio
import queue
import time
from collections import Counter
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

import voice_conversation.session as session_module
from voice_conversation.session import SPOKEN_LIMITS, Session
from voice_conversation.speech import GroqSTT, Limits, Segmenter, cap_spoken, speakable

VAD = NS(is_speech=lambda pcm, rate: any(pcm))
SPEECH = b"\x01\x01" * 1920


# ── turn-taking: he stops waiting soon after Discord stops sending your voice ──
def test_a_sentence_closes_soon_after_discord_stops_sending():
    seg = Segmenter(Limits(), VAD)
    for i in range(20):                                  # 400 ms of speech, then Discord sends nothing
        seg.feed(1, SPEECH, i * 0.02)
    last = 19 * 0.02
    assert seg.expire(last + 0.55) == []
    closed = seg.expire(last + 0.61)
    assert len(closed) == 1                              # it used to wait 0.9 s
    assert Limits().gap_ms == 600 and Limits().end_ms == 900


def test_the_gap_is_tunable_but_never_longer_than_the_end_wait(monkeypatch):
    monkeypatch.setenv("VOICE_PACKET_GAP_MS", "450")
    assert Limits.from_env().gap_ms == 450
    with pytest.raises(ValueError):
        Limits(gap_ms=1200)
    monkeypatch.delenv("VOICE_PACKET_GAP_MS")
    monkeypatch.setenv("VOICE_SPEECH_END_MS", "450")     # an existing shorter end wait keeps voice working
    assert Limits.from_env().gap_ms == 450
    assert Limits(end_ms=450).gap_ms == 450
    monkeypatch.setenv("VOICE_PACKET_GAP_MS", "500")     # an explicit gap longer than it is still refused
    with pytest.raises(ValueError):
        Limits.from_env()


# ── listening: speech-to-text moves to another key when one is rate limited ───
class _CM:
    def __init__(self, value):
        self.value = value

    async def __aenter__(self):
        return self.value

    async def __aexit__(self, *args):
        return False


def _groq(monkeypatch, statuses):
    used = []

    def post(url, headers=None, data=None):
        used.append(headers["Authorization"].split()[-1])
        status = statuses.pop(0)
        body = b'{"text": "Stop.", "segments": [{"text": "Stop.", "no_speech_prob": 0.01, "avg_logprob": -0.1}]}'
        return _CM(NS(status=status, content=NS(read=AsyncMock(side_effect=[body, b""]))))

    monkeypatch.setattr("aiohttp.ClientSession", lambda **kwargs: _CM(NS(post=post)))
    return used


def test_a_rate_limited_key_hands_over_to_the_next(monkeypatch):
    used = _groq(monkeypatch, [429, 200, 200])
    stt = GroqSTT("key-1", ("key-2", "key-3"))
    assert asyncio.run(stt.transcribe(bytes(640))) == "Stop."
    assert asyncio.run(stt.transcribe(bytes(640))) == "Stop."
    assert used == ["key-1", "key-2", "key-2"]            # and it stays on the key that works


def test_when_every_key_is_rate_limited_the_reason_is_kept(monkeypatch):
    used = _groq(monkeypatch, [429, 429])
    with pytest.raises(RuntimeError, match="^stt_http_429$"):
        asyncio.run(GroqSTT("key-1", ("key-2",)).transcribe(bytes(640)))
    assert used == ["key-1", "key-2"]
    used = _groq(monkeypatch, [401])
    with pytest.raises(RuntimeError, match="^stt_http_401$"):     # a bad key is not retried on another
        asyncio.run(GroqSTT("key-1", ("key-2",)).transcribe(bytes(640)))
    assert used == ["key-1"]


# ── speech: readable aloud, and never a monologue ─────────────────────────────
def test_what_he_says_reads_well_aloud():
    raw = "**Fine.** Look at https://example.com/x <@123> 😤 then *this* <:smug:42>\n- one\n- two"
    assert speakable(raw) == "Fine. Look at then this one two"
    assert speakable("Plain words, kept as they are.") == "Plain words, kept as they are."
    assert speakable("100. That is the answer.") == "100. That is the answer."      # not a list
    assert speakable("42. That is the answer.") == "42. That is the answer."
    assert speakable("1. first\n2. second") == "first second"                         # a list
    assert speakable("2 * 3 = 6") == "2 times 3 = 6"
    assert speakable("Read [the guide](https://example.com/guide) today.") == "Read the guide today."
    assert speakable("See https://example.com/x. Then go.") == "See. Then go."
    assert speakable("Read [the article](https://en.wikipedia.org/wiki/Foo_(bar)) now.") == "Read the article now."
    assert speakable("42. That is my answer.\n- one\n- two") == "42. That is my answer. one two"   # bullets below
    assert speakable("1. first\n\n2. second") == "first second"                                     # still a list


def test_a_long_reply_is_cut_at_a_sentence_end():
    reply = "First thought here. Second one follows! A third, perhaps? " * 20
    capped = cap_spoken(reply, 200)
    assert len(capped) <= 200 and capped.endswith(("?", "!", "."))
    assert reply.startswith(capped)
    assert cap_spoken("Short and done.", 200) == "Short and done."
    assert cap_spoken("word " * 100, 50).endswith(".") and len(cap_spoken("word " * 100, 50)) <= 50
    assert len(cap_spoken("x" * 400, 300)) == 300


def test_the_cut_respects_titles_and_quotes():
    mr = "I spoke with Mr. Smith about the matter. He agreed with every single thing that I said there."
    assert cap_spoken(mr, 70) == "I spoke with Mr. Smith about the matter."
    only_title = "Yesterday afternoon I finally spoke with Mr. Smith about the whole matter at length, and he agreed."
    assert cap_spoken(only_title, 70) == "Yesterday afternoon I finally spoke with Mr. Smith about the whole."
    assert cap_spoken(only_title, 47) == "Yesterday afternoon I finally spoke with."    # never ends on "Mr."


def test_the_cut_prefers_a_whole_sentence_or_clause():
    run_on = "Wait. " + "and then it went on and on without stopping " * 10
    assert cap_spoken(run_on, 300) == "Wait."                         # a short whole sentence over a cut mid-thought
    clauses = "Hmph. Fine, I'll tell you about the Fatui since you insist, they serve the Tsaritsa and " + "more " * 40
    assert cap_spoken(clauses, 120) == "Hmph. Fine, I'll tell you about the Fatui since you insist."
    quoted = "He said \u201cStop.\u201d Then he walked away from the whole affair without another word."
    assert cap_spoken(quoted, 30) == "He said \u201cStop.\u201d"


# ── a session that knows the whole call ──────────────────────────────────────
def make_session(**kwargs):
    backend = NS(frames=queue.Queue(128), metrics=Counter(), unhealthy=lambda: False, stop=AsyncMock(), active=True)
    defaults = dict(
        channel_id=10, initiator=1, name="scaramouche", backend=backend,
        stt=NS(transcribe=AsyncMock(return_value="hello")),
        playback=NS(play=AsyncMock(return_value=True), stop=AsyncMock(), vc=NS(is_playing=lambda: False), source=None),
        respond=AsyncMock(return_value="A reply."), synthesize=AsyncMock(return_value=b"audio"),
        remember=AsyncMock(), notify=AsyncMock(), limits=Limits(), vad=VAD,
        mood_of=AsyncMock(return_value=0), name_of=lambda uid: {1: "Kit", 2: "Pearl"}.get(uid, ""),
    )
    defaults.update(kwargs)
    s = Session(**defaults)
    s.participants = {1, 2}
    return s


def test_the_reply_knows_what_everyone_said_aloud():
    async def check():
        contexts = []

        async def respond(uid, text, context, **kw):
            contexts.append(kw.get("transcript") or "")   # the call transcript comes as its own argument
            return "Hmph. Fine."

        s = make_session(respond=respond)
        s.active = True
        s.note_line(1, "make me something")
        s.note_line(2, "I will smack your ass")              # someone else in the call
        s.note_line(None, "Your bravado is almost endearing.")  # what he said
        s.note_line(1, "lol what about food")
        await s.answer(1, "lol what about food", s.generation, s.epochs[1])
        context = contexts[0]
        assert "CALL_TRANSCRIPT_BEGIN" in context and "CALL_TRANSCRIPT_END" in context
        assert "Kit: make me something" in context
        assert "Pearl: I will smack your ass" in context
        assert "Scaramouche (you): Your bravado is almost endearing." in context
        assert "lol what about food" not in context            # it follows as the message, not twice
        assert "Scaramouche (you): Hmph. Fine." in s.call_transcript()  # his reply goes in once spoken

    asyncio.run(check())


def test_old_lines_drop_out_of_the_transcript():
    async def check():  # a Session needs a running loop on Python 3.9
        s = make_session()
        s.note_line(1, "from long ago")
        at, uid, text = s.call_log[0]
        s.call_log[0] = (at - 400, uid, text)
        s.note_line(2, "just now")
        assert [text for _, _, text in s.call_log] == ["just now"]     # forgotten, not only hidden
        transcript = s.call_transcript()
        assert "just now" in transcript and "long ago" not in transcript
        at, uid, text = s.call_log[0]
        s.call_log[0] = (at - 400, uid, text)
        assert s.call_transcript() == "" and not s.call_log           # building a transcript forgets them too
        s.note_line(1, "still here")
        await s.stop()
        assert not s.call_log                                          # nothing outlives the call

    asyncio.run(check())


def test_a_quiet_call_forgets_old_lines_too():
    async def check():
        s = make_session()
        s.active = True
        s.note_line(1, "from long ago")
        at, uid, text = s.call_log[0]
        s.call_log[0] = (at - 400, uid, text)
        listener = asyncio.create_task(s.receive_loop())
        await asyncio.sleep(0.1)
        s.active = False
        await asyncio.gather(listener, return_exceptions=True)
        assert not s.call_log

    asyncio.run(check())


def test_someone_who_leaves_takes_their_lines_with_them():
    async def check():
        s = make_session()
        s.note_line(2, "my secret plan")
        s.note_line(1, "what was that")
        s.note_line(None, "Nothing worth repeating.")
        s.consent(2, False)
        transcript = s.call_transcript()
        assert "secret plan" not in transcript
        assert "Kit: what was that" in transcript and "Nothing worth repeating." in transcript
        assert s.call_log.maxlen == 14

    asyncio.run(check())


def test_heard_lines_go_into_the_transcript():
    async def check():
        s = make_session(stt=NS(transcribe=AsyncMock(return_value="The storm outside has been crazy.")))
        s.active = True
        worker = asyncio.create_task(s.transcribe_loop())
        now = time.monotonic()
        from voice_conversation.speech import Utterance

        s.enqueue(Utterance(2, b"pcm", now - 0.5, now))
        await asyncio.sleep(0.2)
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
        assert "Pearl: The storm outside has been crazy." in s.call_transcript()

    asyncio.run(check())


# ── listening: half a sentence waits for the rest ─────────────────────────────
def _talk(monkeypatch, events, window=None):
    """People speak into the call: ``events`` are (seconds from now, uid, words). Returns the (uid, text) turns he
    answered, and the session."""
    from voice_conversation.speech import Utterance

    async def run():
        answered = []

        async def respond(uid, text, context, **kw):
            answered.append((uid, text))
            return "Hmph."

        if window is not None:
            monkeypatch.setattr(session_module, "CONTINUATION_WINDOW_S", window)
        s = make_session(stt=NS(transcribe=AsyncMock(side_effect=lambda pcm, **kw: pcm.decode())), respond=respond)
        s.active = True
        worker = asyncio.create_task(s.transcribe_loop())
        begin = time.monotonic()
        for at, uid, words in events:
            await asyncio.sleep(max(0, begin + at - time.monotonic()))
            now = time.monotonic()
            s.enqueue(Utterance(uid, words.encode(), now - 0.3, now))
        for _ in range(100):
            if answered:
                break
            await asyncio.sleep(0.05)
        await asyncio.sleep(0.3)  # let anything still queued be heard
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
        if s.response_task:
            await asyncio.gather(s.response_task, return_exceptions=True)
        return answered, s

    return asyncio.run(run())


FRAGMENT = "Scaramouche, I thought the answer was"


def test_an_unfinished_sentence_waits_for_the_rest(monkeypatch):
    answered, s = _talk(monkeypatch, [(0, 1, FRAGMENT), (0.4, 1, "forty.")])
    assert answered == [(1, FRAGMENT + " forty.")]
    assert s.metrics["unfinished_waits"] == 1
    # the transcript holds the finished line once, not its first half
    assert [text for _, uid, text in s.call_log if uid == 1] == [FRAGMENT + " forty."]


def test_a_longer_thinking_pause_is_still_one_sentence(monkeypatch):
    answered, _ = _talk(monkeypatch, [(0, 1, FRAGMENT), (1.2, 1, "forty.")])
    assert answered == [(1, FRAGMENT + " forty.")]


def test_someone_else_talking_in_the_pause_does_not_split_a_sentence(monkeypatch):
    answered, s = _talk(monkeypatch, [(0, 1, FRAGMENT), (0.15, 2, "no way"), (0.31, 1, "forty.")])
    assert answered == [(1, FRAGMENT + " forty.")]                    # one answer, to the whole sentence
    assert "Pearl: no way" in s.call_transcript()                       # Pearl was still heard


def test_half_a_sentence_is_still_answered_if_nothing_follows(monkeypatch):
    answered, s = _talk(monkeypatch, [(0, 1, FRAGMENT)], window=0.3)
    assert answered == [(1, FRAGMENT)]
    assert s.metrics["unfinished_waits"] == 1


def test_a_cue_word_still_joins_what_follows_but_only_waits_briefly(monkeypatch):
    # "maybe", "so", "and"... always meant "more is coming": an urgent second half must not be answered on its own
    answered, _ = _talk(monkeypatch, [(0, 1, "Scaramouche, maybe"), (0.2, 1, "this is serious, I need help")])
    assert answered == [(1, "Scaramouche, maybe this is serious, I need help")]
    # ...but a finished "I think so" is held for the short cue wait, not the unfinished-sentence window
    started = time.monotonic()
    answered, s = _talk(monkeypatch, [(0, 1, "Scaramouche, I think so")])
    assert answered == [(1, "Scaramouche, I think so")]
    assert s.metrics["unfinished_waits"] == 0
    assert time.monotonic() - started < 0.45 + 1.0 + 0.3   # cue wait, generous slack, and _talk's own 0.3 s


def test_a_finished_sentence_does_not_wait(monkeypatch):
    answered, s = _talk(monkeypatch, [(0, 1, "Scaramouche, what is the answer?")])
    assert answered == [(1, "Scaramouche, what is the answer?")]
    assert s.metrics["unfinished_waits"] == 0


@pytest.mark.parametrize("line,unfinished", [
    ("I thought the answer was", True), ("I thought the answer was.", True), ("I was going to say", True),
    ("and then the", True), ("um", True), ("Wait, so,", True), ("I went to the.", True), ("I want to", True),
    ("I already told her.", False), ("I think so", False), ("Yes, I am", False), ("The answer is forty.", False),
    ("Who are you?", False), ("Here it is", False), ("Okay.", False), ("What are you looking at?", False),
])
def test_what_counts_as_half_a_sentence(line, unfinished):
    assert session_module.unfinished_sentence(line) is unfinished


@pytest.mark.parametrize("text,mode", [
    ("tell me a story about the Shogun", "story"),
    ("can you explain the Fatui to me", "story"),
    ("tell me about the Fatui", "story"),
    ("tell us another story", "story"),
    ("hello there", None),
    ("tell me about it", None),           # sayings, not requests
    ("ugh, story of my life", None),
    ("long story short, I left", None),
    ("let me explain", None),             # they are about to talk
    ("Tell a bedtime story", "story"),
    ("Walk us through it", "story"),
    ("I love lore", None),                # a topic word is not a request
    ("Don't explain", None),              # refusals
    ("I don't want a story about lunch", None),
    ("don't tell me a story", None),
    ("Don’t tell me a story", None),      # a curly apostrophe is still a refusal
    ("She told me the news in detail", None),
    ("I can explain why", None),          # an offer, not a request
    ("Can you read us a story?", "story"),
    ("Tell me in detail", "story"),
])
def test_a_story_is_allowed_to_be_longer(text, mode):
    async def check():
        contexts = []
        s = make_session(respond=AsyncMock(side_effect=lambda uid, t, c, **kw: contexts.append(kw) or "Fine."))
        s.active = True
        await s.answer(1, text, s.generation, s.epochs[1])
        if mode:
            assert contexts[0]["voice_length"] == "story" and s.metrics["story_replies"] == 1
        else:
            assert contexts[0]["voice_length"] != "story" and s.metrics["story_replies"] == 0

    asyncio.run(check())


@pytest.mark.parametrize("text,draw,mode", [
    ("hello", 0.1, "short"), ("hello", 0.9, "long"), ("tell me a story", 0.5, "story"),
])
def test_whatever_the_model_writes_he_stops_at_the_limit(monkeypatch, text, draw, mode):
    async def check():
        said = []
        monologue = "This goes on and on, as he does. " * 100
        s = make_session(respond=AsyncMock(return_value=monologue),
                         synthesize=AsyncMock(side_effect=lambda uid, text, **kw: said.append(text) or b"a"))
        monkeypatch.setattr(session_module, "random", NS(random=lambda: draw, choice=lambda seq: seq[0]))
        s.active = True
        await s.answer(1, text, s.generation, s.epochs[1])
        spoken = " ".join(said)
        assert len(spoken) <= SPOKEN_LIMITS[mode] and spoken.endswith(".")
        assert s.respond.await_args.kwargs["voice_length"] == mode

    asyncio.run(check())
    assert SPOKEN_LIMITS == {"short": 300, "long": 600, "story": 1400}   # about 20, 40 and 95 seconds of speech


def _urgent_context():
    from voice_conversation.personality import interruption_context

    return interruption_context("scaramouche", "urgent")


@pytest.mark.parametrize("text,context,kind,capped", [
    ("hello", "Interruption: playful. Brief amusement may color your dialogue.", "", True),
    ("hello", " A previous opted-in session ended when this user left during your speech.", "", True),
    ("Are you serious?", "URGENT", "", True),            # the features' wide urgency check stops banter, not the cap
    ("I'm serious about pizza", "", "", True),
    ("It's not an emergency", "", "", True),
    ("I feel unsafe", "URGENT", "", False),              # distress is never cut short
    ("this is an emergency, I actually need help", "", "", False),
    ("hello", "", "duo", False),                                       # a feature with its own turn
])
def test_incidental_context_does_not_switch_off_the_limit(monkeypatch, text, context, kind, capped):
    async def check():
        said = []
        monologue = "This goes on and on, as he does. " * 100
        s = make_session(respond=AsyncMock(return_value=monologue),
                         synthesize=AsyncMock(side_effect=lambda uid, text, **kw: said.append(text) or b"a"))
        monkeypatch.setattr(session_module, "random", NS(random=lambda: 0.9, choice=lambda seq: seq[0]))
        s.active = True
        if kind:   # a feature turn needs the features router's permission
            s.feature_router = NS(permit=AsyncMock(return_value=True), handle_event=AsyncMock(return_value={}))
        await s.answer(1, text, s.generation, s.epochs[1],
                       feature_context=_urgent_context() if context == "URGENT" else context, feature_kind=kind)
        assert (len(" ".join(said)) <= SPOKEN_LIMITS["long"]) is capped

    asyncio.run(check())


def test_links_and_markup_never_reach_the_voice():
    async def check():
        said = []
        reply = "**Hmph.** Read https://example.com/lore yourself, <@123>. 😤 *Pathetic.*"
        s = make_session(respond=AsyncMock(return_value=reply),
                         synthesize=AsyncMock(side_effect=lambda uid, text, **kw: said.append(text) or b"a"))
        s.active = True
        await s.answer(1, "what is the lore", s.generation, s.epochs[1])
        spoken = " ".join(said)
        assert spoken and "Hmph." in spoken and "Pathetic." in spoken
        for leftover in ("**", "http", "example.com", "<@", "😤", "*"):
            assert leftover not in spoken

    asyncio.run(check())


def test_scripted_lines_are_not_cut():
    async def check():
        said = []
        s = make_session(synthesize=AsyncMock(side_effect=lambda uid, text, **kw: said.append(text) or b"a"))
        s.active = True
        line = "Fine. I'll leave you to your charming company. " * 40      # longer than every cap
        assert await s.submit(1, "", reply=line)
        await asyncio.wait_for(s.response_task, 3)
        assert " ".join(said) == line.strip()

    asyncio.run(check())


# ── the integration hands the reply pipeline a voice reply, not a text message ─
def test_the_reply_pipeline_is_told_it_is_a_voice_call(monkeypatch):
    from test_voice_integration import setup
    from voice_conversation.integration import ReceiveBackend

    async def check():
        service, ctx, channel = setup(monkeypatch)
        service.stt_backup_keys = ("second-key",)
        channel.members = [ctx.author]
        channel.connect = AsyncMock(return_value=NS(channel=channel, disconnect=AsyncMock(), listen=lambda *a: None,
                                                    is_listening=lambda: False))
        monkeypatch.setattr("voice_conversation.integration.shutil.which", lambda n: "/test/ffmpeg")
        monkeypatch.setattr(ReceiveBackend, "client_class", lambda self: object)

        async def start_backend(backend, client):
            backend.vc, backend.active = client, True

        async def start_session(session):
            session.active = True

        monkeypatch.setattr(ReceiveBackend, "start", start_backend)
        monkeypatch.setattr(Session, "start", start_session)
        monkeypatch.setattr(session_module, "Segmenter", lambda *a: NS(users={}, metrics={}))
        try:
            await service.command(ctx, "start")
            session = service.sessions[5]
            assert session.name_of(1) == "Test"
            assert session.stt.keys == ["test", "second-key"]
            session.note_line(1, "earlier")
            transcript = session.call_transcript(answering=(1, "hello"))
            extra = "Voice conversation: spoken dialogue only. Short.  "
            await session.respond(1, "hello", extra, transcript=transcript, voice_length="short")
            kwargs = service.respond.await_args.kwargs
            assert kwargs["voice_call"] == {
                "length": "short",
                "transcript": transcript,
            }
            assert kwargs["extra_context"] == "Voice conversation: spoken dialogue only. Short."
        finally:
            service.sessions.clear()
            await service.bot.close()

    asyncio.run(check())


# ── the reply pipeline in voice mode ─────────────────────────────────────────
@pytest.fixture
def runtime(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    import bot

    return bot


def _request(runtime, message, voice_call):
    from response_context import ResponseRequest

    return ResponseRequest(7, 20, message, "Kit", "<@7>", channel_obj=NS(history=object()), voice_call=voice_call)


def test_voice_replies_search_only_when_asked(runtime):
    call = {"length": "short", "transcript": ""}
    assert not runtime._wants_search(_request(runtime, "what's the weather today?", call))
    assert runtime._wants_search(_request(runtime, "search the weather in Seattle", call))
    assert runtime._wants_search(_request(runtime, "what's the weather today?", None))  # text chat unchanged
    for asked in ("can you search for the score", "look up the score", "Can you Google Kyoto?",
                  "check online for the score", "What's the population of Japan? Look it up."):
        assert runtime._wants_search(_request(runtime, asked, call)), asked
    for not_asked in ("Don't search for this", "Don’t search for our address", "I look up to you",
                      "there was a search party", "no, don't google it", "you don't need to look it up",
                      "I was searching for my keys", "I'll look it up myself", "look it up", "no, search for it",
                      "Scaramouche, look it up", "don't search my address, look it up"):
        assert not runtime._wants_search(_request(runtime, not_asked, call)), not_asked


def test_voice_replies_use_the_call_not_the_text_chat(runtime, monkeypatch):
    fetch = AsyncMock(return_value="CHANNEL_CONTEXT:\nsomeone: typed text")
    monkeypatch.setattr(runtime, "fetch_channel_context", fetch)
    call = {"length": "long", "transcript": "CALL_TRANSCRIPT_BEGIN\nPearl: hi\nCALL_TRANSCRIPT_END"}
    assert asyncio.run(runtime._channel_context_for(_request(runtime, "hi", call))) == call["transcript"]
    fetch.assert_not_awaited()
    assert asyncio.run(runtime._channel_context_for(_request(runtime, "hi", None))).startswith("CHANNEL_CONTEXT")


def test_the_voice_rules_come_last_before_the_line_he_answers(runtime):
    from dataclasses import replace

    from test_response_context import make_context

    context = make_context(runtime, message="lol what about food")
    context.request = replace(context.request, display_name="Kit",
                              voice_call={"length": "short", "transcript": ""})
    runtime._assemble_response_prompt(context)
    lines = context.user_prompt.splitlines()
    assert lines[-1] == "Kit: lol what about food"
    assert lines[-2] == "Current message to answer:"
    assert lines[-3].startswith("VOICE_CALL:") and "One or two short spoken sentences." in lines[-3]
    assert runtime._voice_length_hint(context.request) == "One or two short spoken sentences."
    assert "In this voice call, answer the current message. Use the call transcript" in context.system_prompt
    text_context = make_context(runtime, message="lol what about food")
    runtime._assemble_response_prompt(text_context)
    assert "VOICE_CALL:" not in text_context.user_prompt   # text chat unchanged
    assert "In a group chat, answer the current message. Use the recent channel conversation" in text_context.system_prompt


def _enriched(runtime, monkeypatch, message, voice_call):
    """Run the real prompt enrichment for a message, with the slow lookups stubbed; a web search raises."""
    from dataclasses import replace

    from test_response_context import make_context

    class Searched(Exception):
        pass

    context = make_context(runtime, message=message)
    context.request = replace(context.request, voice_call=voice_call)
    monkeypatch.setattr(runtime, "_retrieve_memory_context", AsyncMock(return_value=NS(fragments=[])))
    monkeypatch.setattr(runtime.mem, "get_scene_state", AsyncMock(return_value=None))
    monkeypatch.setattr(runtime.mem, "consume_phrase", AsyncMock(return_value=False))
    monkeypatch.setattr(runtime, "_partner_prompt_context", AsyncMock(return_value=""))
    monkeypatch.setattr(runtime, "_duo_prompt_context", AsyncMock(return_value=""))
    search = AsyncMock(side_effect=Searched)
    monkeypatch.setattr(runtime, "_grounded_search_bundle", search)
    try:
        asyncio.run(runtime._enrich_response_context(context, ""))
    except Searched:
        pass
    return context, search


def test_a_voice_reply_gets_the_spoken_length_in_the_prompt(runtime, monkeypatch):
    context, _ = _enriched(runtime, monkeypatch, "hello", {"length": "short", "transcript": ""})
    assert "len:One or two short spoken sentences." in context.fragments.raw_state
    text_context, _ = _enriched(runtime, monkeypatch, "hello", None)
    assert f"len:{text_context.derived.response_length_hint}" in text_context.fragments.raw_state


@pytest.mark.parametrize("message,voice,searched", [
    ("what's the weather in Seattle today?", True, False),
    ("search the weather in Seattle", True, True),
    ("Don't search for this", True, False),
    ("what's the weather in Seattle today?", False, True),       # text chat unchanged
])
def test_the_reply_pipeline_searches_in_voice_only_when_asked(runtime, monkeypatch, message, voice, searched):
    _, search = _enriched(runtime, monkeypatch, message, {"length": "long", "transcript": ""} if voice else None)
    assert search.await_count == int(searched)


def test_the_bot_hands_its_spare_groq_keys_to_speech_to_text():
    import ast
    import pathlib

    source = (pathlib.Path(__file__).resolve().parents[1] / "bot.py").read_text(encoding="utf-8")
    calls = [node for node in ast.walk(ast.parse(source))
             if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "VoiceConversation"]
    assert len(calls) == 1
    keys = {keyword.arg: keyword.value for keyword in calls[0].keywords}["stt_backup_keys"]
    assert [name.id for name in keys.elts] == ["GROQ_API_KEY_2", "GROQ_API_KEY_3"]


@pytest.mark.parametrize("message,query", [
    ("Don't search for my address. Look up the weather.", "the weather"),     # the ruled-out part stays here
    ("Can you Google Kyoto?", "Kyoto"),
    ("Hey Scaramouche, search for Kyoto restaurants, but don't look up my address", "Kyoto restaurants"),
    ("What's the population of Japan? Look it up.", "What's the population of Japan"),
    ("I'll look it up myself", None),
    ("Don’t search for our address", None),
    ("What's my address? Don’t search that. Look it up.", None),       # "it" may be what they ruled out
    ("My appointment is at noon. What's the weather in Kyoto? Look it up.", "What's the weather in Kyoto"),
    ("Look up tomorrow's weather, my appointment is at noon.", "tomorrow's weather"),
    ("Search for 3.5 miles in kilometers", "3.5 miles in kilometers"),
    ("Look up the weather in Seattle, Washington", "the weather in Seattle, Washington"),
    ("Scara, look up to the ceiling", None),
    ("What's the score, look it up", "What's the score"),
    # their own remarks, reasons and refusals stay out however they are joined on (ASTRA, 5358a95)
    ("Look up the weather, and my appointment is at noon.", "the weather"),
    ("What's the weather in Kyoto, because my appointment is at noon? Look it up.", "What's the weather in Kyoto"),
    ("Look up the weather, please don't include my address.", "the weather"),
    ("Look up the weather and please don't include my address", "the weather"),
    ("Look up the weather please don't include my address", "the weather"),
    ("Scara, my appointment is at noon. Look it up.", None),
    ("Look up flights to Kyoto and Osaka", "flights to Kyoto and Osaka"),     # an "and" of the query stays
    ("Look up the weather and my appointment is at noon", "the weather"),
    ("Look up the score, and he's my brother", "the score"),                 # someone else's details too
    ("Look up the weather so I know what to wear", "the weather"),
    ("Look up the weather, Scara.", "the weather"),                           # his name is not part of it
    ("Scara what's the weather in Kyoto? Look it up.", "what's the weather in Kyoto"),
    ("What's the weather in Kyoto, Scara? Look it up.", "What's the weather in Kyoto"),
])
def test_only_what_they_asked_for_goes_to_the_search(runtime, monkeypatch, message, query):
    _, search = _enriched(runtime, monkeypatch, message, {"length": "long", "transcript": ""})
    if query is None:
        search.assert_not_awaited()
    else:
        search.assert_awaited_once_with(query)


def test_a_cooldown_is_not_over_until_it_is(tmp_path, monkeypatch):
    from memory import Memory

    memory = Memory("test", db_path=str(tmp_path / "memory.db"), shared_db_path=str(tmp_path / "shared.db"))
    asyncio.run(memory.init())
    clock = [1000.0]
    monkeypatch.setattr("time.time", lambda: clock[0])
    assert asyncio.run(memory.consume_phrase("channel:20", "food_comment", 1800))
    clock[0] = 1000.0 + 1799.5                                   # half a second left still counts
    assert asyncio.run(memory.phrase_cooldown_remaining("channel:20", "food_comment", 1800)) == 1
    clock[0] = 1000.0 + 1800.1
    assert asyncio.run(memory.phrase_cooldown_remaining("channel:20", "food_comment", 1800)) == 0
    assert asyncio.run(memory.consume_phrase("channel:20", "food_comment", 1800))


@pytest.mark.parametrize("message,query", [
    # ASTRA's final review: their own details went out with the search
    ("My appointment is at noon, what's the weather in Kyoto? Look it up.", "what's the weather in Kyoto"),
    ("Look up tomorrow's weather, because my appointment is at noon.", "tomorrow's weather"),
    ("What's my appointment time? The weather in Kyoto, look it up.", "The weather in Kyoto"),
    ("Look up tomorrow's weather since my appointment is at noon", "tomorrow's weather"),
    ("Look up tomorrow's weather, as I have an appointment at noon", "tomorrow's weather"),
    ("what's the weather in Kyoto, my appointment is at noon, look it up", "what's the weather in Kyoto"),
    ("Kyoto weather tomorrow. Look it up.", "Kyoto weather tomorrow"),
    ("Look up tomorrow's weather, since the trip is on Friday.", "tomorrow's weather"),
    ("Pearl is sick, what's the best medicine? Look it up.", "what's the best medicine"),   # not someone's health
    ("Look up movies since 2020", "movies since 2020"),                    # a "since" of the query stays
    ("Look up the cause of the war", "the cause of the war"),
    ("The weather in Seattle, Washington, look it up", "The weather in Seattle, Washington"),
    ("What's the weather in Kyoto? Scara, look it up.", "What's the weather in Kyoto"),   # only his name before it
    # not clear what "it" is: nothing is searched
    ("What's the weather in Kyoto? My appointment is at noon. Look it up.", None),
    ("My appointment is at noon. Look it up.", None),
])
def test_look_it_up_searches_the_subject_said_right_before_it(runtime, monkeypatch, message, query):
    _, search = _enriched(runtime, monkeypatch, message, {"length": "long", "transcript": ""})
    if query is None:
        search.assert_not_awaited()
    else:
        search.assert_awaited_once_with(query)


@pytest.mark.parametrize("message,unclear", [
    ("My appointment is at noon. Look it up.", True),
    ("Scaramouche, look it up", True),
    ("Scara, my appointment is at noon. Look it up.", True),      # only his name is left to look up
    ("What's my address? Don’t search that. Look it up.", True),
    ("What's the weather at my address? Don't include my address. Look it up.", True),  # ruled out, not called off
    ("What's the population of Japan? Look it up.", False),       # clear: it searches
    ("what's the weather today?", False),                         # not asked to look anything up
    ("I'll look it up myself", False),
])
def test_he_asks_what_to_look_up_when_it_is_not_clear(runtime, message, unclear):
    call = {"length": "short", "transcript": ""}
    assert runtime._search_unclear(_request(runtime, message, call)) is unclear
    assert not runtime._search_unclear(_request(runtime, message, None))       # text chat unchanged


def test_an_unclear_look_it_up_reaches_him_as_a_question_to_ask(runtime, monkeypatch):
    context, search = _enriched(runtime, monkeypatch, "My appointment is at noon. Look it up.",
                                {"length": "short", "transcript": ""})
    search.assert_not_awaited()
    assert any("SEARCH_UNCLEAR" in item for item in context.fragments.factual)
    context, _ = _enriched(runtime, monkeypatch, "What's the weather in Kyoto?", {"length": "short", "transcript": ""})
    assert not any("SEARCH_UNCLEAR" in item for item in context.fragments.factual)   # nothing was asked to look up


@pytest.mark.parametrize("message,query", [
    # ASTRA's review of 4868b64: a remark about someone else was taken for what "it" is
    ("What's the weather in Kyoto, she's at the hospital. Look it up.", "What's the weather in Kyoto"),
    ("What's the weather in Kyoto, she has a doctor's appointment there? Look it up.", "What's the weather in Kyoto"),
    ("What's the weather in Kyoto, her flight lands at six. Look it up.", "What's the weather in Kyoto"),
    ("What's the weather in Kyoto, Pearl is at the hospital. Look it up.", "What's the weather in Kyoto"),
    ("What's the weather in Kyoto, Pearl's at the hospital. Look it up.", "What's the weather in Kyoto"),
    ("What's the weather in Kyoto and she's at the hospital? Look it up.", "What's the weather in Kyoto"),
    ("What's the weather in Kyoto, there's a festival. Look it up.", "What's the weather in Kyoto"),  # the question
    ("She's at the hospital, what's the weather in Kyoto? Look it up.", "what's the weather in Kyoto"),
    ("She's at the hospital, so is it raining in Kyoto? Look it up.", "is it raining in Kyoto"),
    ("The trains were late, so is it raining in Kyoto? Look it up.", "is it raining in Kyoto"),
    ("What's the weather in Kyoto, Pearl lives there. Look it up.", "What's the weather in Kyoto"),
    ("Kyoto weather, btw Pearl lives there. Look it up.", "Kyoto weather"),            # an aside
    ("Kyoto weather, by the way Pearl lives there. Look it up.", "Kyoto weather"),
    ("Kyoto weather, also she's at the hospital. Look it up.", "Kyoto weather"),
    ("What is the weather in Kyoto, she's at the hospital. Look it up.", "What is the weather in Kyoto"),
    ("What's the weather in Kyoto, is it raining there? Look it up.", "What's the weather in Kyoto"),  # asked outright
    ("Kyoto weather, I fly there tomorrow. Look it up.", "Kyoto weather"),            # nor one about themselves
    ("What's the score, what's the weather in Kyoto? Look it up.", "what's the weather in Kyoto"),  # the nearest
    # only a remark is left to point at: he asks what to look up
    ("What's the weather in Kyoto? She's at the hospital. Look it up.", None),
    ("Pearl is at the hospital. Look it up.", None),
    ("His flight lands at six. Look it up.", None),
    ("Kyoto weather. Btw, Pearl lives there. Look it up.", None),
    ("Kyoto weather. Also, she is at the hospital. Look it up.", None),
    ("She'll be in Kyoto tomorrow. Look it up.", None),
    ("Her doctor's appointment is in Kyoto. Look it up.", None),
    ("Him and his wife moved to Kyoto. Look it up.", None),
    ("It's Pearl's birthday tomorrow. Look it up.", None),
    ("Pearl's mom works in Kyoto. Look it up.", None),
    # the same remarks after a direct request
    ("Look up the weather in Kyoto, Pearl is at the hospital", "the weather in Kyoto"),
    ("Look up the weather in Kyoto, Pearl's at the hospital", "the weather in Kyoto"),
    ("Look up the weather, her flight lands at six", "the weather"),
    ("Look up the weather and she's at the hospital", "the weather"),
    ("Look up the weather so she knows what to wear", "the weather"),
    ("Look up the weather, by the way Pearl lives in Kyoto", "the weather"),
    ("Look up flights to Osaka, Pearl flies there tomorrow", "flights to Osaka"),
    ("Look up the weather in Kyoto, her doctor's appointment is at noon", "the weather in Kyoto"),
    ("Look up the weather in Kyoto, and her flight lands at six", "the weather in Kyoto"),
    ("Look up the weather in Kyoto, Pearl's mom lives there", "the weather in Kyoto"),
    ("Look up pharmacies in Kyoto, Pearl's sick", "pharmacies in Kyoto"),
    # ASTRA's review of 83ae5c5 (#5): "and" before a statement is cut on both paths
    ("What's the weather in Kyoto, and Pearl's sick. Look it up.", "What's the weather in Kyoto"),
    ("What's the weather in Kyoto, and Pearl's at the hospital. Look it up.", "What's the weather in Kyoto"),
    ("What's the weather in Kyoto, and Pearl's mom is at the hospital. Look it up.", "What's the weather in Kyoto"),
    ("Look up the weather in Kyoto, and Pearl's sick", "the weather in Kyoto"),
    ("Look up the weather in Kyoto, and Pearl's at the hospital", "the weather in Kyoto"),
    ("Look up the weather in Kyoto, and Pearl's mom is at the hospital", "the weather in Kyoto"),
    ("Look up the weather in Kyoto, so Pearl's mom gets medicine", "the weather in Kyoto"),
    ("Look up the weather in Kyoto and Pearl's sick", "the weather in Kyoto"),
    # ASTRA's review of e99c567 (#9): unpunctuated "and"/"so" before a singular statement about someone
    ("Look up pharmacies in Kyoto and Pearl is at the hospital.", "pharmacies in Kyoto"),
    ("Look up pharmacies in Kyoto and Pearl's mom is at the hospital.", "pharmacies in Kyoto"),
    ("Pharmacies in Kyoto and Pearl is at the hospital. Look it up.", "Pharmacies in Kyoto"),
    ("Pharmacies in Kyoto and Pearl's mom is at the hospital. Look it up.", "Pharmacies in Kyoto"),
    ("What's the weather in Kyoto and Pearl is at the hospital. Look it up.", "What's the weather in Kyoto"),
    ("What's the weather in Kyoto and Pearl's mom is at the hospital. Look it up.", "What's the weather in Kyoto"),
    ("Look up pharmacies in Kyoto so Pearl's mom gets medicine", "pharmacies in Kyoto"),
    ("Look up the weather in Kyoto and Pearl lives there", "the weather in Kyoto"),
    # what still searches as before
    ("Kyoto weather tomorrow. Look it up.", "Kyoto weather tomorrow"),
    ("Where is the museum? Look it up.", "Where is the museum"),
    ("Flights that are cheap to Osaka. Look it up.", "Flights that are cheap to Osaka"),
    ("Kyoto's weather tomorrow. Look it up.", "Kyoto's weather tomorrow"),
    ("Look up the weather in Seattle, Washington", "the weather in Seattle, Washington"),
    ("Look up flights to Kyoto and Osaka", "flights to Kyoto and Osaka"),
    ("Look up how big Tokyo and Osaka are", "how big Tokyo and Osaka are"),
    ("Look up the weather in Kyoto and what's on in Osaka", "the weather in Kyoto and what's on in Osaka"),
    ("Look up the movie and what's in it", "the movie and what's in it"),
    ("Look up the weather in Kyoto and what is on in Osaka", "the weather in Kyoto and what is on in Osaka"),
    ("Look up the movie and where it was filmed", "the movie and where it was filmed"),
    # ASTRA's round-3 review of 2687a99 (#9): unpunctuated "and" joining two subjects of one question stays whole,
    # while a complete question before "and" still cuts a trailing statement about someone else
    ("Look up when Romeo and Juliet was published", "when Romeo and Juliet was published"),
    ("Look up when Tom and Jerry was created", "when Tom and Jerry was created"),
    ("Look up when Taylor Swift and Travis Kelce met", "when Taylor Swift and Travis Kelce met"),
    ("Look up how many games the Lakers and Celtics won last year", "how many games the Lakers and Celtics won last year"),
    ("Look up when the Beatles and the Stones toured", "when the Beatles and the Stones toured"),
    ("Look up when the pharmacy opens and Pearl is at the hospital", "when the pharmacy opens"),
    ("Look up when Romeo and Juliet was published and Pearl is at the hospital", "when Romeo and Juliet was published"),
    # Supervisor review #4: unlisted verbs and ambiguous lowercase subjects must cut safely; named compound subjects stay whole
    ("Look up when the bakery bakes and Pearl is at the hospital", "when the bakery bakes"),
    ("Look up when the ferry docks and Pearl's mom is waiting", "when the ferry docks"),
    ("Look up where the parade marches and Pearl is at the hospital", "where the parade marches"),
    ("Look up when the tulips bloom and Pearl is at the hospital", None),  # round 4: ambiguous -> ask, don't guess
    ("Look up when the shop shuts and Pearl is at the hospital", "when the shop shuts"),
    ("Look up when the kids and Pearl was at the park", None),            # round 4: ambiguous -> ask, don't guess
    ("Look up who Simon and Garfunkel was", "who Simon and Garfunkel was"),
    ("Look up where Lewis and Clark went", "where Lewis and Clark went"),
    ("Look up whether Ben and Jerry's is open", "whether Ben and Jerry's is open"),
    # ASTRA's round-4 review of 8e03583 (#6 & #7): infinitives after place names cut; capitalized names stay whole;
    # ambiguous lowercase/unlisted-verb cases ask instead of guessing or truncating.
    ("Look up where to eat in Kyoto and Pearl is at the hospital", "where to eat in Kyoto"),
    ("Look up where to buy medicine in Kyoto and Pearl's mom is at the hospital", "where to buy medicine in Kyoto"),
    ("Look up where to find a pharmacy in Kyoto and Pearl is sick", "where to find a pharmacy in Kyoto"),
    ("Look up how to reach Kyoto and Pearl is in rehab", "how to reach Kyoto"),
    ("Look up when Will and Jada met", "when Will and Jada met"),
    ("Look up when Bonnie and Clyde met", "when Bonnie and Clyde met"),
    ("Look up when Pride and Prejudice was published", "when Pride and Prejudice was published"),
    ("Look up how many games the Bulls and Lakers won", "how many games the Bulls and Lakers won"),
    ("Look up when the warriors and lakers met", None),
    ("Look up when romeo and juliet was published", None),
    # ASTRA's review of 48bdd71 (#5): a remark after "and" whose verb is not a listed singular one, two people joined
    # by "and", a negated modal, and capitalization that carries no information
    ("Look up where to eat in Kyoto and Pearl tested positive", "where to eat in Kyoto"),
    ("Look up where to eat in Kyoto and Pearl broke her arm", "where to eat in Kyoto"),
    ("Look up where to eat in Kyoto and Pearl just checked into rehab", "where to eat in Kyoto"),
    ("Look up when to visit Rome and Anna starts chemo tomorrow", "when to visit Rome"),
    ("Look up where to eat in Kyoto and Pearl and Pat are at the clinic", "where to eat in Kyoto"),
    ("Look up when the last train is and Pearl can't go home", "when the last train is"),
    ("Look up Where Is Kyoto and Pearl is in rehab", "Where Is Kyoto"),
    ("Look up WHERE IS OSAKA AND PEARL IS AT THE HOSPITAL", "WHERE IS OSAKA"),
    ("Look up when cats and dogs was released", None),   # not truncated to "when cats": he asks
    # and what must stay whole
    ("Look up flights to Kyoto and Osaka in May", "flights to Kyoto and Osaka in May"),
    ("Look up when Will and Grace aired", "when Will and Grace aired"),
    # ASTRA's review of b56ea90 (#7): Title-case and contracted remarks, and a name in a script without capitals
    ("Look up where to eat in Kyoto and Pearl Is At The Hospital", "where to eat in Kyoto"),
    ("Look up where to eat in Kyoto and Pearl Tested Positive", "where to eat in Kyoto"),
    ("Look up where to eat in Kyoto and Pearl's pregnant", "where to eat in Kyoto"),
    ("Look up where to eat in Kyoto and Pearl's starting treatment", "where to eat in Kyoto"),
    ("Look up where to eat in Kyoto and 珍珠 is pregnant", "where to eat in Kyoto"),
    # (#8): joined places, titles and a shared predicate stay whole
    ("Look up restaurants in Kyoto and Osaka open after midnight", "restaurants in Kyoto and Osaka open after midnight"),
    ("Look up flights to Kyoto and Osaka in may", "flights to Kyoto and Osaka in may"),
    ("Look up trains between London and Paris that leave before noon",
     "trains between London and Paris that leave before noon"),
    ("Look up who wrote War and Peace and when it was published", "who wrote War and Peace and when it was published"),
    ("Look up how to reset my password and keep my account safe", "how to reset my password and keep my account safe"),
    # ASTRA's review of 7c3f9ea: a modifier before the family member, an adverb, an aside
    ("Look up where to eat in Kyoto and Pearl's little sister was discharged", "where to eat in Kyoto"),
    ("Look up where to eat in Kyoto and Pearl almost died", "where to eat in Kyoto"),
    ("Look up where to eat in Kyoto and by the way Pearl has cancer", "where to eat in Kyoto"),
])
def test_look_it_up_never_searches_a_remark_about_someone_else(runtime, monkeypatch, message, query):
    _, search = _enriched(runtime, monkeypatch, message, {"length": "long", "transcript": ""})
    if query is None:
        search.assert_not_awaited()
    else:
        search.assert_awaited_once_with(query)


@pytest.mark.parametrize("message", [
    "Look up when the warriors and lakers met",
    "Look up when the kids and Pearl was at the park",
    "Look up when the tulips bloom and Pearl is at the hospital",
    "Look up when romeo and juliet was published",
])
def test_ambiguous_and_question_asks_instead_of_searching_or_truncating(runtime, monkeypatch, message):
    call = {"length": "short", "transcript": ""}
    req = _request(runtime, message, call)
    assert not runtime._wants_search(req)
    assert runtime._search_unclear(req) is True
    context, search = _enriched(runtime, monkeypatch, message, call)
    search.assert_not_awaited()
    assert any("SEARCH_UNCLEAR" in item for item in context.fragments.factual)


@pytest.mark.parametrize("message,unclear", [
    ("What's the weather in Kyoto? She's at the hospital. Look it up.", True),
    ("Pearl is at the hospital. Look it up.", True),
])
def test_he_asks_what_to_look_up_when_only_a_remark_comes_before_it(runtime, message, unclear):
    assert runtime._search_unclear(_request(runtime, message, {"length": "short", "transcript": ""})) is unclear


@pytest.mark.parametrize("message,query", [
    # ASTRA's review of 4868b64: a search they called off was made anyway
    ("Look up the weather in Kyoto. Actually, don't search.", None),
    ("Look up the weather in Kyoto. Never mind.", None),
    ("Look up the weather in Kyoto, never mind", None),
    ("Look up the weather in Kyoto, actually don't", None),
    ("Look up the weather in Kyoto actually never mind", None),           # said without a pause
    ("Look up the weather in Kyoto. Forget it.", None),
    ("Search for flights to Osaka. Scratch that.", None),
    ("What's the weather in Kyoto? Look it up. No, don't.", None),
    ("What's the weather in Kyoto? Look it up. Actually, don't look it up.", None),
    ("Look up the weather in Kyoto. Actually, don't look it up.", None),
    ("Look up the weather in Kyoto. Never mind then.", None),
    ("Search for flights to Osaka. Don't search anymore.", None),
    ("Look up the weather in Kyoto, nvm", None),
    ("Look up the weather in Kyoto. Cancel that.", None),
    ("Look up the weather in Kyoto. No need.", None),
    ("Look up the weather in Kyoto. Don't bother.", None),
    ("Search for flights to Osaka. No, don't do that.", None),
    ("Look up the weather in Kyoto. Actually, don't check online.", None),
    ("Look up the weather in Kyoto. Don't google it.", None),
    ("Look up the weather in Kyoto. Okay don't bother.", None),
    ("Look up the weather in Kyoto. Scara don't bother.", None),
    ("Look up the weather in Kyoto. Never mind for now.", None),
    ("Look up the weather in Kyoto. Never mind Scara.", None),
    ("look up the weather in kyoto never mind", None),                     # said without a pause
    ("look up the weather in kyoto scratch that", None),
    # what they ask for after calling one off stands
    ("Look up the weather in Kyoto. Never mind. Look up flights to Osaka.", "flights to Osaka"),
    ("Look up the weather in Kyoto. Never mind. Look up flights to Osaka. Actually, never mind.", None),  # the last
    ("Never mind, look up flights to Osaka.", "flights to Osaka"),
    # ruling something out is not calling the search off
    ("Look up the weather in Kyoto. Don't search my address.", "the weather in Kyoto"),
    ("Look up the weather in Kyoto, but never mind the rain", "the weather in Kyoto"),
    ("Look up what actually happened in Kyoto", "what actually happened in Kyoto"),
    ("How do I cancel it? Look it up.", "How do I cancel it"),
    ("Look up how to cancel it", "how to cancel it"),
    ("Look up the album Nevermind by Nirvana", "the album Nevermind by Nirvana"),
    ("Don't search for my address. Look up the weather.", "the weather"),
    # ASTRA's review of 83ae5c5 (#6): polite cancellations and unpunctuated capitalized "Never mind"
    ("Look up the weather in Kyoto. Please don't search.", None),
    ("Look up the weather in Kyoto. Actually, please don't.", None),
    ("Look up the weather in Kyoto. Please don't look it up.", None),
    ("What's the weather in Kyoto? Look it up. Please don't look it up.", None),
    ("Look up the weather in Kyoto, please don't search.", None),
    ("Look up the weather in Kyoto please don't search", None),
    ("Look up the weather in Kyoto Never mind", None),
    # ruling something out politely is still not calling the search off
    ("Look up the weather in Kyoto, please don't include my address", "the weather in Kyoto"),
    ("Look up the weather in Kyoto, please don't search my address", "the weather in Kyoto"),
])
def test_a_search_they_call_off_is_not_made(runtime, monkeypatch, message, query):
    _, search = _enriched(runtime, monkeypatch, message, {"length": "long", "transcript": ""})
    if query is None:
        search.assert_not_awaited()
    else:
        search.assert_awaited_once_with(query)


def test_a_search_they_called_off_is_not_asked_about_either(runtime):
    call = {"length": "short", "transcript": ""}
    for message in ("Look up the weather in Kyoto. Actually, don't search.", "What's the weather? Look it up. Never mind.",
                    "What's the weather in Kyoto? Look it up. Actually, don't look it up.",
                    "Look up the weather in Kyoto. Please don't search.",
                    "What's the weather in Kyoto? Look it up. Please don't look it up."):
        assert not runtime._search_unclear(_request(runtime, message, call)), message
        assert not runtime._wants_search(_request(runtime, message, call)), message
