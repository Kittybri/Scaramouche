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
        return _CM(NS(status=status, content=NS(read=AsyncMock(return_value=body))))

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
    raw = "**Fine.** Look at https://example.com/x <@123> 😤 then *this* <:smug:42>\n- one\n2. two"
    assert speakable(raw) == "Fine. Look at then this one two"
    assert speakable("Plain words, kept as they are.") == "Plain words, kept as they are."


def test_a_long_reply_is_cut_at_a_sentence_end():
    reply = "First thought here. Second one follows! A third, perhaps? " * 20
    capped = cap_spoken(reply, 200)
    assert len(capped) <= 200 and capped.endswith(("?", "!", "."))
    assert reply.startswith(capped)
    assert cap_spoken("Short and done.", 200) == "Short and done."
    assert cap_spoken("word " * 100, 50).endswith(".") and len(cap_spoken("word " * 100, 50)) <= 51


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

        async def respond(uid, text, context):
            contexts.append(context)
            return "Hmph. Fine."

        s = make_session(respond=respond)
        s.active = True
        s.note_line(2, "I will smack your ass")              # someone else in the call
        s.note_line(None, "Your bravado is almost endearing.")  # what he said
        s.note_line(1, "lol what about food")
        await s.answer(1, "lol what about food", s.generation, s.epochs[1])
        context = contexts[0]
        assert "CALL_TRANSCRIPT_BEGIN" in context and "CALL_TRANSCRIPT_END" in context
        assert "Pearl: I will smack your ass" in context
        assert "Scaramouche (you): Your bravado is almost endearing." in context
        assert "Kit: lol what about food" in context
        assert "Scaramouche (you): Hmph. Fine." in s.call_transcript()  # his reply goes in once spoken

    asyncio.run(check())


def test_old_lines_drop_out_of_the_transcript():
    async def check():  # a Session needs a running loop on Python 3.9
        s = make_session()
        s.note_line(1, "from long ago")
        at, uid, text = s.call_log[0]
        s.call_log[0] = (at - 400, uid, text)
        s.note_line(2, "just now")
        transcript = s.call_transcript()
        assert "just now" in transcript and "long ago" not in transcript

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
])
def test_a_story_is_allowed_to_be_longer(text, mode):
    async def check():
        contexts = []
        s = make_session(respond=AsyncMock(side_effect=lambda uid, t, c: contexts.append(c) or "Fine."))
        s.active = True
        await s.answer(1, text, s.generation, s.epochs[1])
        if mode:
            assert "VOICE_LENGTH:story" in contexts[0] and s.metrics["story_replies"] == 1
        else:
            assert "VOICE_LENGTH:story" not in contexts[0] and s.metrics["story_replies"] == 0

    asyncio.run(check())


@pytest.mark.parametrize("draw,mode", [(0.1, "short"), (0.9, "long")])
def test_whatever_the_model_writes_he_stops_at_the_limit(monkeypatch, draw, mode):
    async def check():
        said = []
        monologue = "This goes on and on, as he does. " * 80
        s = make_session(respond=AsyncMock(return_value=monologue),
                         synthesize=AsyncMock(side_effect=lambda uid, text: said.append(text) or b"a"))
        monkeypatch.setattr(session_module, "random", NS(random=lambda: draw, choice=lambda seq: seq[0]))
        s.active = True
        await s.answer(1, "hello", s.generation, s.epochs[1])
        spoken = " ".join(said)
        assert len(spoken) <= SPOKEN_LIMITS[mode] and spoken.endswith(".")
        assert f"VOICE_LENGTH:{mode}" in s.respond.await_args.args[2]

    asyncio.run(check())


def test_links_and_markup_never_reach_the_voice():
    async def check():
        said = []
        reply = "**Hmph.** Read https://example.com/lore yourself, <@123>. 😤 *Pathetic.*"
        s = make_session(respond=AsyncMock(return_value=reply),
                         synthesize=AsyncMock(side_effect=lambda uid, text: said.append(text) or b"a"))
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
        s = make_session(synthesize=AsyncMock(side_effect=lambda uid, text: said.append(text) or b"a"))
        s.active = True
        line = "Fine. I'll leave you to your charming company. " * 12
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
            extra = ("Voice conversation: spoken dialogue only. Short. VOICE_LENGTH:short\n"
                     "CALL_TRANSCRIPT_BEGIN (said aloud)\nTest: hello\nCALL_TRANSCRIPT_END\n  ")
            await session.respond(1, "hello", extra)
            kwargs = service.respond.await_args.kwargs
            assert kwargs["voice_call"] == {
                "length": "short",
                "transcript": "CALL_TRANSCRIPT_BEGIN (said aloud)\nTest: hello\nCALL_TRANSCRIPT_END",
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
