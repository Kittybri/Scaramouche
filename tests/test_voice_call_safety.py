"""Scaramouche's voice calls after ASTRA's full audit (December 2026): what is said aloud stays where it belongs,
another room cannot disturb the call, he joins only when asked, and he hears whole answers and whole requests."""

import asyncio
import contextlib
import inspect
import time
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

import voice_conversation.session as session_module
from test_voice_smart import make_session
from voice_commands import join_intent
from voice_conversation.session import CREDENTIAL_WARNING, is_interrupt_keyword, talks_over
from voice_conversation.speech import GroqSTT, Utterance, read_body

CREDENTIAL = "my password is hunter2222"


@pytest.fixture
def runtime(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    import bot

    return bot


def _hear(session, uid, words):
    now = time.monotonic()
    session.enqueue(Utterance(uid, words.encode(), now - 0.3, now))


async def _stop(session, worker):
    worker.cancel()
    await asyncio.gather(worker, return_exceptions=True)
    for task in (session.response_task, session.pending_response_task):
        if task and not task.done():
            task.cancel()
        if task:
            await asyncio.gather(task, return_exceptions=True)


def _service():
    from voice_conversation.integration import VoiceConversation

    return VoiceConversation(NS(), NS(), "scaramouche", AsyncMock(), AsyncMock(), "key")


# ── what is said aloud stays where it belongs ────────────────────────────────
def test_a_spoken_credential_never_reaches_the_transcript_or_the_model():
    async def check():
        said = []
        s = make_session(stt=NS(transcribe=AsyncMock(side_effect=lambda pcm: pcm.decode())),
                         synthesize=AsyncMock(side_effect=lambda uid, text: said.append(text) or b"a"))
        s.active = True
        worker = asyncio.create_task(s.transcribe_loop())
        _hear(s, 2, "Pearl here, " + CREDENTIAL)          # not said to him
        await asyncio.sleep(0.3)
        _hear(s, 1, "Scaramouche, " + CREDENTIAL)          # said to him
        await asyncio.sleep(0.6)
        await _stop(s, worker)
        assert "hunter2222" not in s.call_transcript()
        s.respond.assert_not_awaited()                     # the model never saw it
        assert " ".join(said) == CREDENTIAL_WARNING          # he says why instead of answering
        assert s.metrics["credentials_withheld"] == 2
        s.note_line(2, CREDENTIAL)                         # nor can anything else put it in the transcript
        assert all("hunter2222" not in text for _, _, text in s.call_log)

    asyncio.run(check())


def test_deleting_their_data_takes_their_words_out_of_live_calls():
    async def check():
        service = _service()
        s = make_session()
        service.sessions[5] = s
        s.note_line(2, "my secret plan")
        s.note_line(1, "hello")
        await service.forget_call_lines(2)
        transcript = s.call_transcript()
        assert "secret plan" not in transcript and "hello" in transcript

    asyncio.run(check())


def test_privacy_deletion_and_forget_clear_the_call_transcript(runtime):
    assert runtime.PRIVACY_DELETION.stages["voice_call_transcript"] == runtime.VOICE_CONVERSATION.forget_call_lines
    assert "VOICE_CONVERSATION.forget_call_lines(ctx.author.id)" in inspect.getsource(runtime.forget_cmd.callback)


# ── another room cannot disturb the call ─────────────────────────────────────
def test_a_mute_in_another_room_leaves_the_call_alone(monkeypatch):
    from test_voice_integration import setup

    async def check():
        service, ctx, channel = setup(monkeypatch)
        service.bot._connection.user = NS(id=9)
        s = make_session()
        s.channel_id, s.participants = channel.id, {1}
        service.sessions[ctx.guild.id] = s
        for index in range(12):
            s.backend.frames.put_nowait((1, b"pcm", index))
        elsewhere = NS(id=999)
        someone = NS(id=3, bot=False, guild=ctx.guild)
        s.consent = Mock(wraps=s.consent)
        try:
            await service.voice_state(someone, NS(channel=elsewhere), NS(channel=elsewhere, deaf=False, self_deaf=False))
            assert s.backend.frames.qsize() == 12           # all 240 ms of Kit's audio is still there
            s.consent.assert_not_called()                    # a stranger elsewhere is not "leaving" this call
        finally:
            service.sessions.clear()
            await service.bot.close()

    asyncio.run(check())


def test_someone_leaving_takes_only_their_own_audio_with_them():
    async def check():
        s = make_session()
        for index in range(6):
            s.backend.frames.put_nowait((1 if index % 2 else 2, b"pcm", index))
        s.consent(2, False)
        assert [frame[2] for frame in list(s.backend.frames.queue)] == [1, 3, 5]   # Kit's audio, in order

    asyncio.run(check())


# ── he joins only when asked, and only where the asker could go ──────────────
@pytest.mark.parametrize("text,join", [
    ("Scara, your voice chat was fun yesterday", False),     # a remark about the call
    ("Scara, no voice chat please", False),                  # a refusal
    ("Scara, I can't join voice chat", False),               # about themselves
    ("Scara, voice chat?", True),
    ("scara voice chat please", True),
    ("Scaramouche join voice chat", True),
])
def test_he_joins_when_asked_not_when_the_call_is_mentioned(text, join):
    assert bool(join_intent(text, "scaramouche")) is join


def test_a_request_from_outside_voice_never_picks_a_room_they_cannot_join():
    service = _service()
    me, asker = NS(id=9), NS(id=1)

    def room(name, private):
        def permissions_for(who):
            allowed = who is me or not private
            return NS(view_channel=allowed, connect=allowed, speak=allowed)

        return NS(name=name, permissions_for=permissions_for)

    lounge, staff = room("lounge", False), room("staff-only", True)
    ctx = NS(guild=NS(me=me, voice_channels=[staff, lounge]), author=asker, channel=NS(name="staff-only"))
    assert service.remote_room(ctx) is lounge               # not the private room named like this chat
    ctx.guild.voice_channels = [staff]
    assert service.remote_room(ctx) is None                 # and never the only room, if it is theirs to see


# ── whole answers from speech-to-text ────────────────────────────────────────
class _CM:
    def __init__(self, value):
        self.value = value

    async def __aenter__(self):
        return self.value

    async def __aexit__(self, *args):
        return False


def test_a_transcription_that_arrives_in_pieces_is_read_whole(monkeypatch):
    body = b'{"text": "Stop.", "segments": [{"text": "Stop.", "no_speech_prob": 0.01, "avg_logprob": -0.1}]}'
    pieces = [body[:20], body[20:], b""]
    response = NS(status=200, content=NS(read=AsyncMock(side_effect=lambda size: pieces.pop(0))))
    monkeypatch.setattr("aiohttp.ClientSession", lambda **kwargs: _CM(NS(post=lambda *a, **k: _CM(response))))
    assert asyncio.run(GroqSTT("key").transcribe(bytes(640))) == "Stop."


def test_an_oversized_answer_is_still_refused():
    content = NS(read=AsyncMock(side_effect=[b"x" * 40000, b"x" * 40000, b""]))
    with pytest.raises(ValueError):
        asyncio.run(read_body(content, 65536))


# ── a newcomer may answer his greeting without taking over ───────────────────
def test_a_newcomer_may_answer_his_greeting_without_taking_over():
    async def check():
        s = make_session()
        s.mode = "CONVERSATION"
        s.focus, s.focus_until = 1, time.monotonic() + 60   # talking with Kit
        s.welcome(2)                                        # Pearl joins and is greeted
        assert s.focus == 1
        assert s.relevant(1, "What about tomorrow?")         # Kit keeps the conversation
        assert s.relevant(2, "hi there")                     # Pearl may answer the greeting
        s.welcome_until[2] = time.monotonic() - 1
        assert not s.relevant(2, "hi there")                 # ...for a short while
        s.focus, s.focus_until = None, 0
        s.welcome(2)                                        # with nobody else talking to him, she has his ear
        assert s.focus == 2

    asyncio.run(check())


def test_joining_the_call_does_not_take_the_conversation(monkeypatch):
    from test_voice_integration import setup

    async def check():
        service, ctx, channel = setup(monkeypatch)
        service.bot._connection.user = NS(id=9)
        s = make_session()
        s.channel_id = channel.id
        s.focus, s.focus_until = 1, time.monotonic() + 60
        service.sessions[ctx.guild.id] = s
        service.enroll = AsyncMock(return_value=True)
        service.queue_greeting = Mock()
        newcomer = NS(id=2, bot=False, guild=ctx.guild)
        try:
            await service.voice_state(newcomer, NS(channel=None), NS(channel=channel))
            assert s.focus == 1                              # Kit keeps the conversation
            assert 2 not in s.welcome_until                  # no window before a greeting is actually delivered
            service.queue_greeting.assert_called_once_with(s, newcomer)
        finally:
            service.sessions.clear()
            await service.bot.close()

    asyncio.run(check())


# ── "don't stop" keeps him going ─────────────────────────────────────────────
@pytest.mark.parametrize("line,stops,go_on", [
    ("Please don't stop telling that story", False, True),
    ("Don’t stop, keep going", False, True),
    ("go on", False, True),
    ("There is no hurry", False, True),                      # reassurance is a request to go on too
    ("stop", True, False),
    ("Stop, don't keep going", True, False),                 # "keep going" refused is no request to go on
    ("Go on. Actually, stop", True, False),                  # the last instruction counts
    ("I have no idea", False, False),                        # "no" in passing is not "No!"
    ("No, wait", True, False),
    ("Scaramouche, no", True, False),
    ("Scaramouche, stop talking", True, False),
    ("wait", True, False),
])
def test_asking_him_to_go_on_does_not_stop_him(line, stops, go_on):
    assert is_interrupt_keyword(line, "scaramouche") is stops
    if go_on:
        assert not talks_over(line)                          # not "talking over him" either


def test_the_listener_keeps_him_talking_when_asked_to():
    async def check():
        s = make_session(stt=NS(transcribe=AsyncMock(side_effect=lambda pcm: pcm.decode())))
        s.active = True
        s.focus, s.focus_until = 1, time.monotonic() + 60
        s.interrupt = AsyncMock()
        s.response_task = asyncio.get_running_loop().create_future()   # mid-reply
        s.state = session_module.State.BOT_SPEAKING
        worker = asyncio.create_task(s.transcribe_loop())
        _hear(s, 1, "Please don't stop telling that story")
        await asyncio.sleep(0.3)
        await _stop(s, worker)
        s.interrupt.assert_not_awaited()

    asyncio.run(check())


# ── review of 4d687ea ────────────────────────────────────────────────────────
def test_speech_in_flight_when_their_data_is_deleted_is_dropped():
    async def check():
        release = asyncio.Event()

        async def transcribe(pcm):
            await release.wait()            # still being transcribed when the deletion runs
            return pcm.decode()

        s = make_session(stt=NS(transcribe=transcribe))
        s.active = True
        service = _service()
        service.sessions[5] = s
        worker = asyncio.create_task(s.transcribe_loop())
        _hear(s, 1, "Scaramouche, remember my secret plan")
        _hear(s, 1, "Scaramouche, and the other one")       # queued behind it
        await asyncio.sleep(0.1)
        await service.forget_call_lines(1)
        release.set()
        await asyncio.sleep(0.5)
        await _stop(s, worker)
        assert "secret plan" not in s.call_transcript() and "other one" not in s.call_transcript()
        s.respond.assert_not_awaited()                     # nothing from before the deletion is answered
        assert 1 in s.participants                         # they are still in the call

    asyncio.run(check())


def test_keep_going_lets_him_finish_without_another_reply():
    async def check():
        s = make_session(stt=NS(transcribe=AsyncMock(side_effect=lambda pcm: pcm.decode())))
        s.active = True
        s.focus, s.focus_until = 1, time.monotonic() + 60
        s.interrupt = AsyncMock()
        s.response_task = asyncio.get_running_loop().create_future()   # mid-reply
        s.state = session_module.State.BOT_SPEAKING
        worker = asyncio.create_task(s.transcribe_loop())
        _hear(s, 1, "keep going")
        await asyncio.sleep(0.3)
        assert s.pending_response_task is None             # no extra answer to "keep going" afterwards
        await _stop(s, worker)
        s.interrupt.assert_not_awaited()

    asyncio.run(check())


def test_answering_a_newcomer_does_not_end_the_other_conversation():
    async def check():
        s = make_session()
        s.active = True
        s.mode = "CONVERSATION"
        s.focus, s.focus_until = 1, time.monotonic() + 60   # talking with Kit
        s.welcome(2)                                        # Pearl joins
        await s.dispatch_response(2, "Hi there!", s.epochs[2], time.monotonic(), {})
        await asyncio.gather(s.response_task, return_exceptions=True)
        assert s.relevant(1, "What about tomorrow?")         # Kit still has the conversation
        assert s.relevant(2, "how are you")                  # and Pearl stays in it for now
        s.welcome_until[2] = time.monotonic() + 1
        s.keep_attention(2)                                  # each time he finishes speaking to her
        assert s.welcome_until[2] > time.monotonic() + 80 and s.focus == 1

    asyncio.run(check())


def test_someone_waiting_is_heard_when_a_place_opens(monkeypatch):
    from test_voice_integration import setup

    async def check():
        service, ctx, channel = setup(monkeypatch)
        service.bot._connection.user = NS(id=9)
        s = make_session()
        s.channel_id, s.active = channel.id, True
        s.participants = {1, 2, 3, 4}                       # the call is full
        service.sessions[ctx.guild.id] = s

        def member(uid, *, bot=False):
            return NS(id=uid, bot=bot, guild=ctx.guild, voice=NS(channel=channel))

        channel.members = [member(1), member(2), member(3), member(5), member(9, bot=True)]
        ctx.guild.get_channel = lambda cid: channel if cid == channel.id else None
        try:
            await service.voice_state(member(4), NS(channel=channel), NS(channel=None))
            assert s.participants == {1, 2, 3, 5}           # the fifth person is heard once a place opens
        finally:
            service.sessions.clear()
            await service.bot.close()

    asyncio.run(check())


def test_a_reader_that_stops_on_its_own_marks_the_session_unhealthy():
    pytest.importorskip("discord.ext.voice_recv")
    from voice_conversation.receive import ReceiveBackend

    async def check():
        backend = ReceiveBackend(lambda: {1})
        vc = NS(listen=Mock(), stop_listening=Mock(), is_listening=lambda: True,
                _reader=NS(packet_router=NS(destroy_all_decoders=Mock())), ws=NS(speak=AsyncMock()))
        await backend.start(vc)
        assert not backend.unhealthy()
        after = vc.listen.call_args.kwargs["after"]
        after(None)                                         # the reader stopped without an error
        assert backend.unhealthy()
        quiet = ReceiveBackend(lambda: {1})
        await quiet.start(vc)
        after = vc.listen.call_args.kwargs["after"]
        await quiet.stop()
        after(None)                                         # stopping it on purpose is not a failure
        assert not quiet.failed

    asyncio.run(check())


def test_saying_what_he_said_long_ago_is_not_echo():
    async def check():
        s = make_session()
        s.recent_outputs.append("fine whatever you say")
        s.state = session_module.State.LISTENING
        s.spoke_until = time.monotonic() - 300                # he said it five minutes ago
        assert not s.echo_of_own_words("fine whatever you say", time.monotonic())
        s.spoke_until = time.monotonic()                      # right after he said it, it is his echo
        assert s.echo_of_own_words("fine whatever you say", time.monotonic())

    asyncio.run(check())


def test_the_credential_warning_waits_its_turn_instead_of_being_skipped():
    async def check():
        said = []
        s = make_session(stt=NS(transcribe=AsyncMock(side_effect=lambda pcm: pcm.decode())),
                         synthesize=AsyncMock(side_effect=lambda uid, text: said.append(text) or b"a"))
        s.active = True
        busy = asyncio.get_running_loop().create_future()
        s.response_task = busy                               # answering someone else
        worker = asyncio.create_task(s.transcribe_loop())
        _hear(s, 1, CREDENTIAL + ", Scaramouche")            # said to him, without cutting in
        await asyncio.sleep(0.2)
        assert not busy.done()                               # his other reply was not interrupted
        busy.set_result(None)                                # that reply ends
        await asyncio.sleep(0.6)
        await _stop(s, worker)
        assert " ".join(said) == CREDENTIAL_WARNING
        s.respond.assert_not_awaited()

    asyncio.run(check())


# ── ASTRA's full findings (first audit 9-17 and the 4d687ea review) ──────────
@pytest.mark.parametrize("text,joins", [
    ("Scara, no voice chat please.", False),
    ("Scara, voice chat ended.", False),
    ("Scara, I can't join voice chat.", False),
    ("Scara, voice chat?", True),
    ("Scara, join voice chat.", True),
])
def test_only_an_invitation_makes_him_join(text, joins):
    from voice_commands import VoiceCommands

    async def check():
        service = NS(name="scaramouche", partner_id=0, sessions={}, command=AsyncMock(), stt_key="", bot=NS())
        handler = VoiceCommands(service)
        message = NS(guild=NS(id=5), author=NS(bot=False, voice=NS(channel=NS(id=10))), content=text,
                     attachments=[], mentions=[], reply=AsyncMock())
        await handler.maybe_join(message, NS())
        assert service.command.await_count == int(joins)

    asyncio.run(check())


def test_deletion_cancels_a_pending_answer_and_hears_what_comes_next():
    async def check():
        s = make_session(stt=NS(transcribe=AsyncMock(side_effect=lambda pcm: pcm.decode())))
        s.active = True
        service = _service()
        service.sessions[5] = s
        busy = asyncio.get_running_loop().create_future()
        s.response_task = busy                               # answering someone else
        worker = asyncio.create_task(s.transcribe_loop())
        _hear(s, 1, "what was my secret again, Scaramouche")  # waits as a pending answer
        await asyncio.sleep(0.2)
        assert s.pending_response_user == 1
        await service.forget_call_lines(1)
        assert s.pending_response_task is None               # the old turn is gone
        busy.set_result(None)
        _hear(s, 1, "Scaramouche, hello again")              # after the deletion: heard as usual
        await asyncio.sleep(0.5)
        await _stop(s, worker)
        assert [call.args[1] for call in s.respond.await_args_list] == ["Scaramouche, hello again"]

    asyncio.run(check())


def test_a_reader_that_stops_without_a_word_is_noticed_but_a_quiet_room_is_fine():
    pytest.importorskip("discord.ext.voice_recv")
    from voice_conversation.receive import ReceiveBackend

    async def check():
        listening = [True]
        vc = NS(listen=Mock(), stop_listening=Mock(), is_listening=lambda: listening[0],
                _reader=NS(packet_router=NS(destroy_all_decoders=Mock())), ws=NS(speak=AsyncMock()))
        backend = ReceiveBackend(lambda: {1})
        await backend.start(vc)
        assert not backend.unhealthy()                       # a quiet room with a working reader is healthy
        listening[0] = False                                 # the reader stopped and never said so
        assert backend.unhealthy()

    asyncio.run(check())


def test_a_line_that_never_played_is_not_taken_for_echo():
    async def check():
        playback = NS(play=AsyncMock(side_effect=RuntimeError("playback_unavailable")), stop=AsyncMock(),
                      vc=NS(is_playing=lambda: False), source=None)
        s = make_session(playback=playback, respond=AsyncMock(return_value="Try again."))
        s.active = True
        with contextlib.suppress(Exception):
            await s.answer(1, "hello", s.generation, s.epochs[1])
        assert "try again" not in s.recent_outputs

    asyncio.run(check())


def test_a_dropped_turn_leaves_him_listening():
    async def check():
        s = make_session(stt=NS(transcribe=AsyncMock(side_effect=lambda pcm: pcm.decode())))
        s.active = True
        worker = asyncio.create_task(s.transcribe_loop())
        _hear(s, 1, "yeah")                                  # a listener's acknowledgement, not a turn
        await asyncio.sleep(0.3)
        assert s.state == session_module.State.LISTENING     # not stuck showing TRANSCRIBING
        await _stop(s, worker)

    asyncio.run(check())


@pytest.mark.parametrize("text,quoted", [
    ("今日は晴れです", False),                               # no game words at all
    ("we should attack the boss", True),
    ("we should attack 今日は", False),                        # every word must be game talk
    ("yes please", False),                                   # allowed words, but nothing about the game
])
def test_mockingbird_only_quotes_game_talk(text, quoted):
    from voice_conversation.personality import safe_parody

    assert safe_parody(text) is quoted


def test_leaving_a_half_started_session_still_cleans_up():
    async def check():
        service = _service()
        vc = NS(disconnect=AsyncMock(), channel=NS(send=AsyncMock()))
        s = make_session()
        s.backend.vc = None                                  # the receiver has not taken the connection yet
        s.stop = AsyncMock()
        service.sessions[5] = s
        service.clients[5] = vc                              # held from the moment it was made
        await service.leave(5)
        s.stop.assert_awaited_once()
        vc.disconnect.assert_awaited_once()
        assert 5 not in service.clients

    asyncio.run(check())


def test_a_failed_start_disconnects_exactly_once(monkeypatch):
    from test_voice_integration import setup
    from voice_conversation.integration import ReceiveBackend

    async def check():
        service, ctx, channel = setup(monkeypatch)
        client = NS(channel=channel, disconnect=AsyncMock(), listen=lambda *a: None, is_listening=lambda: False)
        channel.connect = AsyncMock(return_value=client)
        monkeypatch.setattr("voice_conversation.integration.shutil.which", lambda n: "/test/ffmpeg")
        monkeypatch.setattr(ReceiveBackend, "client_class", lambda self: object)

        async def broken(backend, vc):
            raise RuntimeError("receiver failed to start")

        monkeypatch.setattr(ReceiveBackend, "start", broken)
        monkeypatch.setattr(session_module, "Segmenter", lambda *a: NS(users={}, metrics={}))
        prepare = AsyncMock(return_value="")
        monkeypatch.setattr("voice_conversation.integration.prepare_level_options", prepare)
        try:
            await service.command(ctx, "start")
            client.disconnect.assert_awaited_once()
            assert not service.sessions and not service.clients
            prepare.assert_awaited_once()                    # the FFmpeg check ran off the event loop first
        finally:
            service.sessions.clear()
            await service.bot.close()

    asyncio.run(check())


def test_a_split_name_still_asks_him_to_leave():
    from voice_conversation import names

    assert names.leave_intent("Scara Mouche, leave the call", "scaramouche")
    assert names.leave_intent("Scaramouche, leave the call", "scaramouche")
    assert not names.leave_intent("Wanderer, leave the call", "scaramouche")


def test_the_first_ffmpeg_check_does_not_freeze_the_bot(monkeypatch):
    def slow_run(*args, **kwargs):
        time.sleep(0.2)                                      # ffmpeg -filters can take seconds
        return NS(stdout=" loudnorm  ")

    monkeypatch.setattr(session_module.subprocess, "run", slow_run)
    session_module.level_options.cache_clear()

    async def check():
        fired, started = [], time.monotonic()
        asyncio.get_running_loop().call_later(0.01, lambda: fired.append(time.monotonic() - started))
        options = await session_module.prepare_level_options()   # the bot keeps running meanwhile
        await asyncio.sleep(0)
        assert fired and fired[0] < 0.15 and "loudnorm" in options

    try:
        asyncio.run(check())
    finally:
        session_module.level_options.cache_clear()
