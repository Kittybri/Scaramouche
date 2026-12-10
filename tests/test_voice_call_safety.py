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
        s = make_session(stt=NS(transcribe=AsyncMock(side_effect=lambda pcm, **kw: pcm.decode())),
                         synthesize=AsyncMock(side_effect=lambda uid, text, **kw: said.append(text) or b"a"))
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
        s = make_session(stt=NS(transcribe=AsyncMock(side_effect=lambda pcm, **kw: pcm.decode())))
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

        async def transcribe(pcm, *, still=None):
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
        s = make_session(stt=NS(transcribe=AsyncMock(side_effect=lambda pcm, **kw: pcm.decode())))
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
        s = make_session(stt=NS(transcribe=AsyncMock(side_effect=lambda pcm, **kw: pcm.decode())),
                         synthesize=AsyncMock(side_effect=lambda uid, text, **kw: said.append(text) or b"a"))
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
        s = make_session(stt=NS(transcribe=AsyncMock(side_effect=lambda pcm, **kw: pcm.decode())))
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
        s = make_session(stt=NS(transcribe=AsyncMock(side_effect=lambda pcm, **kw: pcm.decode())))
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


# ── ASTRA's final review of 33a23af ──────────────────────────────────────────
def _rows_about(paths, uid):
    """Every row in these SQLite files that belongs to the user: user_id columns and user-scoped keys."""
    import sqlite3

    found = {}
    for path in paths:
        with sqlite3.connect(path) as db:
            tables = [row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")]
            for table in tables:
                if table == "privacy_deletion_jobs":
                    continue  # the deletion's own ledger
                columns = [row[1] for row in db.execute(f"PRAGMA table_info({table})")]
                checks = [f"{c}=?" for c in columns if c == "user_id"]
                checks += [f"CAST({c} AS TEXT) LIKE ?" for c in columns if c in {"scope", "scope_key", "owner"}]
                if not checks:
                    continue
                params = [uid if "LIKE" not in c else f"%:user:{uid}%" for c in checks]
                count = db.execute(f"SELECT COUNT(*) FROM {table} WHERE {' OR '.join(checks)}", params).fetchone()[0]
                if count:
                    found[table] = count
    return found


def test_a_reply_still_being_made_when_their_data_is_deleted_writes_nothing_back(runtime, monkeypatch, tmp_path):
    """The voice reply kept generating after the deletion cancelled it, then saved their message, mood and milestones
    back into the database the deletion had just emptied."""
    from memory import Memory
    from privacy_deletion import PrivacyDeletionCoordinator

    async def check():
        memory = Memory("audit", db_path=str(tmp_path / "audit.db"), shared_db_path=str(tmp_path / "shared.db"))
        await memory.init()
        await memory.upsert_user(7, "seven", "Seven")
        await memory.add_message(7, 44, "user", "an older line")
        monkeypatch.setattr(runtime, "mem", memory)
        deletion = PrivacyDeletionCoordinator(memory.db_path, {
            "memory_local": memory.reset_user_local, "memory_shared": memory.reset_user_shared,
        })
        monkeypatch.setattr(runtime, "PRIVACY_DELETION", deletion)
        monkeypatch.setattr(runtime, "_learn_user_state", AsyncMock())   # its own stores; the database is what counts
        monkeypatch.setattr(runtime, "_self_model_policy", lambda: NS(observe=AsyncMock()))

        async def context(request, user, interaction):
            return runtime._minimal_response_context(request, user, interaction)

        thinking, release = asyncio.Event(), asyncio.Event()

        async def slow_model(context):
            thinking.set()
            await release.wait()
            return runtime.GeneratedResponse("Fine. Keep your plan.", context, False, "", 1, False)

        monkeypatch.setattr(runtime, "_load_response_context", context)
        monkeypatch.setattr(runtime, "_generate_character_reply", slow_model)
        user = await memory.get_user(7)
        reply = asyncio.create_task(runtime.get_response(
            7, 44, "Scaramouche, I love you. My secret plan is to win.", user, "Seven", "<@7>", defer_delivery=True,
        ))
        await thinking.wait()
        assert (await deletion.run(7)).complete
        paths = (memory.db_path, memory.shared_db_path)
        assert _rows_about(paths, 7) == {}                 # the deletion emptied the database
        release.set()
        assert await reply                                 # the reply still comes back for the call to drop
        assert _rows_about(paths, 7) == {}                 # and nothing of theirs was written back

        # a reply made after the deletion is new conversation and is saved as usual
        reply = asyncio.create_task(runtime.get_response(7, 44, "Hello again.", {}, "Seven", "<@7>", defer_delivery=True))
        await thinking.wait()
        release.set()
        await reply
        assert _rows_about(paths, 7)

    asyncio.run(check())


def test_a_deletion_waits_for_writes_under_way_and_refuses_later_ones(tmp_path):
    from memory import Memory
    from privacy_deletion import PrivacyDeletionCoordinator

    async def check():
        memory = Memory("audit", db_path=str(tmp_path / "audit.db"), shared_db_path=str(tmp_path / "shared.db"))
        await memory.init()
        order = []

        async def wipe(uid):
            order.append("wipe")
            await memory.reset_user_local(uid)

        deletion = PrivacyDeletionCoordinator(memory.db_path, {"memory_local": wipe})
        before = deletion.write_epoch(7)
        writing, finish = asyncio.Event(), asyncio.Event()

        async def reply_saving():
            async with deletion.writes(7, before) as may_write:
                assert may_write
                writing.set()
                await finish.wait()
                await memory.add_message(7, 44, "user", "said just before the deletion")
                order.append("saved")

        saver = asyncio.create_task(reply_saving())
        await writing.wait()
        run = asyncio.create_task(deletion.run(7))
        await asyncio.sleep(0.1)
        assert order == [] and deletion.deleting(7)       # it waits for the write already under way
        async with deletion.writes(7) as may_write:
            assert not may_write                           # nothing new while it runs
        finish.set()
        await saver
        assert (await run).complete
        assert order == ["saved", "wipe"]                  # so that write is deleted with the rest
        assert _rows_about((memory.db_path,), 7) == {}
        async with deletion.writes(7, before) as may_write:
            assert not may_write                           # a reply begun before the deletion stays refused
        async with deletion.writes(7, deletion.write_epoch(7)) as may_write:
            assert may_write                               # one begun after it is not
        assert not deletion.deleting(7)

    asyncio.run(check())


def _started_voice(monkeypatch):
    """A joined call with the live callbacks (respond, remember) built by the real start flow."""
    from test_voice_integration import setup

    service, ctx, channel = setup(monkeypatch)
    channel.members = [ctx.author]
    vc = NS(channel=channel, disconnect=AsyncMock(), listen=Mock(), is_listening=lambda: False)
    channel.connect = AsyncMock(return_value=vc)
    monkeypatch.setattr("voice_conversation.integration.shutil.which", lambda n: "/test/ffmpeg")
    monkeypatch.setattr("voice_conversation.integration.ReceiveBackend.client_class", lambda s: object)

    async def start(backend, client):
        backend.vc, backend.active = client, True

    async def start_session(session):
        session.active = True

    monkeypatch.setattr("voice_conversation.integration.ReceiveBackend.start", start)
    monkeypatch.setattr("voice_conversation.integration.Session.start", start_session)
    monkeypatch.setattr("voice_conversation.session.Segmenter", lambda *a: NS(users={}, metrics={}))
    service.queue_greeting = Mock()
    return service, ctx, channel


def test_the_voice_reply_carries_when_it_started_and_saves_nothing_during_their_deletion(monkeypatch, tmp_path):
    from privacy_deletion import PrivacyDeletionCoordinator

    async def check():
        service, ctx, channel = _started_voice(monkeypatch)
        deletion = PrivacyDeletionCoordinator(str(tmp_path / "ledger.db"), {})
        service.privacy = deletion
        try:
            await service.command(ctx, "start")
            session = service.sessions[5]
            await session.respond(1, "Scaramouche, hello", "Voice context")
            assert service.respond.call_args.kwargs["privacy_epoch"] == deletion.write_epoch(1)
            deletion._epochs[1] += 1
            deletion._deleting[1] += 1                     # their deletion is running
            service.respond.reset_mock()
            assert await session.respond(1, "Scaramouche, hello", "Voice context") == ""
            service.respond.assert_not_awaited()           # nothing is made for them meanwhile
            service.mem.upsert_user.reset_mock()
            await session.remember(1, "Spoken part")
            service.mem.add_message.assert_not_awaited()   # and what he just said to them is not saved
            del deletion._deleting[1]
            await session.remember(1, "Spoken part")
            service.mem.add_message.assert_awaited_with(1, 10, "assistant", "[voice spoken] Spoken part")
            deletion.is_pending = AsyncMock(return_value=True)   # a deletion left unfinished (retry pending)
            assert await session.respond(1, "Scaramouche, hello", "Voice context") == ""
            service.respond.assert_not_awaited()
        finally:
            await service.close()
            await service.bot.close()

    asyncio.run(check())


def test_the_bot_wires_voice_and_text_replies_to_the_deletion(runtime):
    assert runtime.VOICE_CONVERSATION.privacy is runtime.PRIVACY_DELETION
    dispatch = inspect.getsource(runtime._dispatch_message)
    taken = dispatch.index("interaction.privacy_epoch = PRIVACY_DELETION.write_epoch(message.author.id)")
    assert taken < dispatch.index("await PRIVACY_DELETION.is_pending(message.author.id)")


def test_a_text_reply_made_while_their_data_was_deleted_is_not_saved(runtime, monkeypatch):
    from interaction_policy import InteractionContext
    from privacy_deletion import PrivacyDeletionCoordinator

    async def check():
        deletion = PrivacyDeletionCoordinator(":memory:", {})
        monkeypatch.setattr(runtime, "PRIVACY_DELETION", deletion)
        saved = AsyncMock()
        monkeypatch.setattr(runtime, "mem", NS(add_message=saved))
        monkeypatch.setattr(runtime, "_record_generated_reply_state", AsyncMock())
        interaction = InteractionContext(user_id=7, channel_id=44)
        interaction.privacy_epoch = deletion.write_epoch(7)
        prepared = NS(user_id=7, channel_id=44, content="my plan")
        deletion._epochs[7] += 1                            # deleted while the reply was being made
        await runtime._record_assistant_delivery(NS(), interaction, prepared, "Fine.")
        await runtime._remember_media_delivery(NS(), interaction, prepared, "image", "Fine.")
        await runtime._record_delivered_reply(7, "Fine.", interaction.privacy_epoch)
        saved.assert_not_awaited()
        runtime._record_generated_reply_state.assert_not_awaited()
        interaction.privacy_epoch = deletion.write_epoch(7)  # a message that arrived after it
        await runtime._record_assistant_delivery(NS(), interaction, prepared, "Fine.")
        saved.assert_awaited_once_with(7, 44, "assistant", "Fine.")

    asyncio.run(check())


def test_a_reply_to_a_message_from_before_their_deletion_saves_nothing(runtime, monkeypatch):
    """The epoch is the one taken when their message arrived: a deletion that ran before the reply even began is
    still noticed, and a reply that is not deferred records nothing either."""
    from interaction_policy import classify
    from privacy_deletion import PrivacyDeletionCoordinator

    async def check():
        deletion = PrivacyDeletionCoordinator(":memory:", {})
        monkeypatch.setattr(runtime, "PRIVACY_DELETION", deletion)
        learned, claimed, recorded = AsyncMock(), AsyncMock(return_value={}), AsyncMock()
        monkeypatch.setattr(runtime, "_apply_interaction_learning", learned)
        monkeypatch.setattr(runtime, "_claim_response_progression", claimed)
        monkeypatch.setattr(runtime, "_record_generated_reply_state", recorded)

        async def context(request, user, interaction):
            return runtime._minimal_response_context(request, user, interaction)

        async def model(context):
            return runtime.GeneratedResponse("Fine.", context, False, "", 1, False)

        monkeypatch.setattr(runtime, "_load_response_context", context)
        monkeypatch.setattr(runtime, "_generate_character_reply", model)
        interaction = classify("hello", user_id=7, channel_id=44)
        interaction.privacy_epoch = deletion.write_epoch(7)  # their message arrived
        deletion._epochs[7] += 1                              # then their deletion ran, before the reply began
        assert await runtime.get_response(7, 44, "hello", {}, "Seven", "<@7>", interaction=interaction)
        learned.assert_not_awaited()
        claimed.assert_not_awaited()
        recorded.assert_not_awaited()

        interaction = classify("hello", user_id=7, channel_id=44)
        interaction.privacy_epoch = deletion.write_epoch(7)  # a message that arrived after it
        assert await runtime.get_response(7, 44, "hello", {}, "Seven", "<@7>", interaction=interaction)
        learned.assert_awaited_once()
        claimed.assert_awaited_once()
        recorded.assert_awaited_once()

    asyncio.run(check())


def test_a_priority_reply_made_while_their_data_was_deleted_is_not_saved(runtime, monkeypatch):
    from interaction_policy import classify
    from privacy_deletion import PrivacyDeletionCoordinator

    async def check():
        deletion = PrivacyDeletionCoordinator(":memory:", {})
        monkeypatch.setattr(runtime, "PRIVACY_DELETION", deletion)
        saved = AsyncMock()
        monkeypatch.setattr(runtime, "mem", NS(add_message=saved))
        monkeypatch.setattr(runtime, "get_response", AsyncMock(return_value="Stay where you are."))
        message = NS(author=NS(id=17, display_name="Seventeen", mention="<@17>"), channel=NS(id=22), guild=None,
                     content="I feel unsafe and need someone.", reply=AsyncMock())
        for deleted in (True, False):
            interaction = classify(message.content, user_id=17, channel_id=17, direct=True)
            interaction.user = {"trust": 10}
            interaction.privacy_epoch = deletion.write_epoch(17)
            if deleted:
                deletion._epochs[17] += 1                     # deleted while the reply was being made
            await runtime._priority_reply(message, interaction)
            assert message.reply.await_count == (1 if deleted else 2)   # it is sent either way
            assert saved.await_count == (0 if deleted else 1)          # and saved only when not deleted

    asyncio.run(check())


@pytest.mark.parametrize("line", [
    "Scara, I can't go on like this.",
    "I need help, I can't go on.",
    "Go ahead, what's your favorite game?",
])
def test_go_on_inside_something_else_is_heard_while_he_talks(line):
    """These were taken for "keep going" and ignored while he spoke: distress, and a question."""
    from voice_conversation.session import asks_to_go_on

    assert not asks_to_go_on(line)

    async def check():
        s = make_session(stt=NS(transcribe=AsyncMock(side_effect=lambda pcm, **kw: pcm.decode())))
        s.active = True
        s.focus, s.focus_until = 1, time.monotonic() + 60
        s.interrupt = AsyncMock()
        s.response_task = asyncio.get_running_loop().create_future()   # mid-reply
        s.state = session_module.State.BOT_SPEAKING
        worker = asyncio.create_task(s.transcribe_loop())
        _hear(s, 1, line)
        await asyncio.sleep(0.6)
        assert s.pending_response_user == 1                # answered once he has stopped
        await _stop(s, worker)
        s.interrupt.assert_awaited()                       # he stops for them
        assert s.metrics["asked_to_go_on"] == 0

    asyncio.run(check())


@pytest.mark.parametrize("line,go_on", [
    ("Sorry, go ahead", True),
    ("No, keep going", True),
    ("Keep going, I'm listening", True),
    ("No rush, take your time.", True),
    ("There's no hurry, Scaramouche", True),
    ("Don't mind me, carry on", True),
    ("Continue the story", True),
    ("go on go on", True),
    ("Go ahead and tell me about Inazuma", False),         # a new request
    ("Keep going with your plan, it's bad", False),        # something else said too
    ("I'm listening", False),                              # only next to a request to go on
    ("Don't keep going", False),                           # a refusal
    ("Don't stop me now", False),
    ("Keep going?", False),                                # a question asks something
    ("Help, don't stop, someone is hurting me", False),    # needs an answer
])
def test_only_a_whole_request_to_go_on_counts(line, go_on):
    from voice_conversation.session import asks_to_go_on

    assert asks_to_go_on(line) is go_on


def test_a_line_the_safety_check_flags_is_never_taken_for_go_on(monkeypatch):
    """Whatever the protective check flags reaches him, even when its words are only "keep going"."""
    import awareness_features
    from voice_conversation.session import asks_to_go_on

    real = awareness_features.classify_safety
    monkeypatch.setattr(awareness_features, "classify_safety",
                        lambda text: NS(protective=True) if "keep going" in text.lower() else real(text))
    assert not asks_to_go_on("Keep going")
    assert asks_to_go_on("Carry on")


@pytest.mark.parametrize("text,in_voice,join", [
    ("Scara, can Pearl join voice chat?", False, False),      # someone else joining
    ("Scara, I asked Pearl to join voice chat.", False, False),
    ("Scara, nobody wants you to join voice chat.", False, False),
    ("Scara, tell Pearl to join vc", False, False),
    ("Scara, Pearl should join vc", False, False),
    ("Scara, can Pearl join the call?", True, False),
    ("Scara, I asked Pearl to join the call", True, False),
    ("Scara, join vc and no, I changed my mind", False, False),   # taken back
    ("Scara, can you join voice chat?", False, True),         # asked to come in himself
    ("Scara, join us in vc please", False, True),
    ("Hey Scara, can you hop into voice chat real quick?", False, True),
    ("Scara, I want you to join voice chat", False, True),
    ("Scara, join the call please", True, True),
    # his name has to say who is asked: opening the invitation or closing it (ASTRA, 5358a95)
    ("Join VC and tell Scara to come too.", False, False),
    ("Join VC so we can talk about Scaramouche.", False, False),
    ("Scara, join the voice channel and tell me what happened.", False, True),
    ("Join voice chat, Scara.", False, True),
    ("Join vc scara", False, True),
    ("Scara, join vc so we can talk about Scaramouche", False, True),
    ("Scara, join vc because I'm bored", False, True),              # their reason does not stop it
    ("Scara, join vc and never mind, forget it", False, False),     # taken back
    ("Voice chat, Scara?", False, True),
    ("Voice chat ended, Scara", False, False),                      # a remark about it
    ("Scara, voice chat so boring", False, False),                  # a bare invitation has nothing after it
])
def test_he_joins_only_when_he_is_the_one_asked_to_come_in(text, in_voice, join):
    assert bool(join_intent(text, "scaramouche", in_voice=in_voice)) is join


@pytest.mark.parametrize("speaker,stops", [
    (2, True),      # Pearl, whom he is answering
    (1, False),     # Kit, the person he was talking with before
])
def test_the_person_he_is_answering_is_the_one_who_can_talk_over_him(speaker, stops):
    """Talking with Kit, he greets Pearl and answers her: her words over his reply stop him, Kit's do not."""
    async def check():
        s = make_session(stt=NS(transcribe=AsyncMock(side_effect=lambda pcm, **kw: pcm.decode())))
        s.active = True
        s.focus, s.focus_until = 1, time.monotonic() + 60     # Kit keeps his attention
        s.interrupt = AsyncMock()
        s.current_user = 2                                    # the reply is for Pearl
        s.response_task = asyncio.get_running_loop().create_future()
        s.state = session_module.State.BOT_SPEAKING
        worker = asyncio.create_task(s.transcribe_loop())
        _hear(s, speaker, "I have no idea.")
        await asyncio.sleep(0.3)
        await _stop(s, worker)
        assert s.interrupt.await_count == int(stops)

    asyncio.run(check())


def test_in_natural_mode_too_only_the_person_he_is_answering_stops_him():
    async def check():
        s = make_session()
        s.active = True
        s.interrupt_mode = "NATURAL"
        s.focus, s.focus_until = 1, time.monotonic() + 60
        s.interrupt = AsyncMock()
        s.current_user = 2
        s.response_task = asyncio.get_running_loop().create_future()
        await s.speech(1, s.limits.barge_ms + 100, time.monotonic())
        s.interrupt.assert_not_awaited()                      # Kit, not the one being answered
        await s.speech(2, s.limits.barge_ms + 100, time.monotonic())
        s.interrupt.assert_awaited_once()                     # Pearl
        s.response_task.cancel()
        s.response_task = None
        s.interrupt.reset_mock()
        await s.speech(1, s.limits.barge_ms + 100, time.monotonic())
        s.interrupt.assert_awaited_once()                     # not answering anyone: the person he talks with

    asyncio.run(check())


def test_his_focus_can_still_tell_him_to_stop_while_he_answers_someone_else():
    async def check():
        s = make_session(stt=NS(transcribe=AsyncMock(side_effect=lambda pcm, **kw: pcm.decode())))
        s.active = True
        s.focus, s.focus_until = 1, time.monotonic() + 60
        s.interrupt = AsyncMock()
        s.current_user = 2
        s.response_task = asyncio.get_running_loop().create_future()
        s.state = session_module.State.BOT_SPEAKING
        worker = asyncio.create_task(s.transcribe_loop())
        _hear(s, 1, "Wait")
        await asyncio.sleep(0.3)
        await _stop(s, worker)
        s.interrupt.assert_awaited_once()                     # an explicit "wait" still counts

    asyncio.run(check())


def test_the_person_he_is_answering_can_say_wait_before_he_speaks():
    """While he is still preparing Pearl's answer (thinking, not speaking), her "wait" stops it."""
    async def check():
        s = make_session(stt=NS(transcribe=AsyncMock(side_effect=lambda pcm, **kw: pcm.decode())))
        s.active = True
        s.focus, s.focus_until = 1, time.monotonic() + 60
        s.interrupt = AsyncMock()
        s.current_user = 2
        s.response_task = asyncio.get_running_loop().create_future()
        s.state = session_module.State.THINKING
        worker = asyncio.create_task(s.transcribe_loop())
        _hear(s, 2, "Wait")
        await asyncio.sleep(0.3)
        await _stop(s, worker)
        s.interrupt.assert_awaited_once()

    asyncio.run(check())


@pytest.mark.parametrize("played", [False, True])
def test_a_newcomer_gets_the_short_window_only_once_his_greeting_was_heard(monkeypatch, played):
    """The window opened as soon as the greeting was scheduled, even when it never played, and the greeting itself
    then stretched it from 30 to 90 seconds."""
    async def check():
        monkeypatch.setattr("voice_conversation.integration.random.random", lambda: 0.75)
        service = _service()
        s = make_session(playback=NS(play=AsyncMock(return_value=played), stop=AsyncMock(),
                                     vc=NS(is_playing=lambda: False), source=None))
        s.active = True
        s.focus, s.focus_until = 1, time.monotonic() + 60   # talking with Kit
        pearl = NS(id=2, guild=NS(id=5), display_name="Pearl")
        service.queue_greeting(s, pearl)
        await asyncio.wait_for(asyncio.gather(*list(service.greeting_tasks.values())), 5)
        await asyncio.gather(s.response_task, return_exceptions=True)   # the greeting has finished
        s.playback.play.assert_awaited()                     # he did try to greet her
        if not played:
            assert 2 not in s.welcome_until                  # never heard: no window
        else:
            left = s.welcome_until[2] - time.monotonic()
            assert 25 < left <= 30                           # heard: the short window, from when it ended
            assert s.focus == 1
            await s.dispatch_response(2, "Hi there!", s.epochs[2], time.monotonic(), {})
            await asyncio.gather(s.response_task, return_exceptions=True)
            assert s.welcome_until[2] - time.monotonic() > 80   # once he answers her, the longer one

    asyncio.run(check())


def test_a_start_cancelled_halfway_leaves_no_connection_behind(monkeypatch):
    """Cancelled after the connection was made (during the FFmpeg check): the client stayed connected, and neither
    leave() nor close() could disconnect it."""
    from test_voice_integration import setup
    from voice_conversation.integration import ReceiveBackend

    async def check():
        service, ctx, channel = setup(monkeypatch)
        client = NS(channel=channel, disconnect=AsyncMock(), listen=lambda *a: None, is_listening=lambda: False)
        channel.connect = AsyncMock(return_value=client)
        monkeypatch.setattr("voice_conversation.integration.shutil.which", lambda n: "/test/ffmpeg")
        monkeypatch.setattr(ReceiveBackend, "client_class", lambda self: object)
        checking, never = asyncio.Event(), asyncio.Event()

        async def slow_check():
            checking.set()
            await never.wait()

        monkeypatch.setattr("voice_conversation.integration.prepare_level_options", slow_check)
        try:
            start = asyncio.create_task(service.command(ctx, "start"))
            await checking.wait()
            assert service.clients and not service.sessions   # connected; no session yet
            start.cancel()
            await asyncio.gather(start, return_exceptions=True)
            assert start.cancelled()                           # the cancellation still goes through
            client.disconnect.assert_awaited_once()
            assert not service.clients and not service.sessions
        finally:
            await service.bot.close()

    asyncio.run(check())


def test_leave_and_close_disconnect_a_connection_that_never_got_a_session():
    async def check():
        service = _service()
        stray = NS(disconnect=AsyncMock())
        service.clients[5] = stray
        await service.leave(5)
        stray.disconnect.assert_awaited_once()
        assert not service.clients
        other = NS(disconnect=AsyncMock())
        service.clients[6] = other
        await service.close()
        other.disconnect.assert_awaited_once()
        assert not service.clients

    asyncio.run(check())


def test_an_old_line_does_not_count_as_echo_again_after_he_says_something_else(monkeypatch):
    """"Try again" five minutes after he said it is someone talking, also once he has just said something else:
    the time of his latest line used to count for every line he remembered."""
    import types

    offset = [0.0]
    clock = types.SimpleNamespace(**{name: getattr(time, name) for name in dir(time) if not name.startswith("_")})
    clock.monotonic = lambda: time.monotonic() + offset[0]
    monkeypatch.setattr(session_module, "time", clock)

    async def check():
        s = make_session(respond=AsyncMock(side_effect=["Try again.", "Whatever you say, then."]))
        s.active = True
        await s.answer(1, "hello", s.generation, s.epochs[1])
        assert s.echo_of_own_words("try again", clock.monotonic())             # just said: its echo
        offset[0] += 300                                                      # five minutes later
        assert not s.echo_of_own_words("try again", clock.monotonic())
        await s.answer(1, "again", s.generation, s.epochs[1])                 # he says something else
        assert s.echo_of_own_words("whatever you say then", clock.monotonic())
        assert not s.echo_of_own_words("try again", clock.monotonic())        # still someone talking

    asyncio.run(check())


def test_a_line_discord_refused_to_play_is_not_taken_for_echo():
    import discord

    async def check():
        playback = NS(play=AsyncMock(side_effect=discord.ClientException("Not connected to voice.")), stop=AsyncMock(),
                      vc=NS(is_playing=lambda: False), source=None)
        s = make_session(playback=playback, respond=AsyncMock(return_value="Try again."))
        s.active = True
        with contextlib.suppress(Exception):
            await s.answer(1, "hello", s.generation, s.epochs[1])
        assert "try again" not in s.recent_outputs
        assert not s.echo_of_own_words("try again", time.monotonic())

    asyncio.run(check())


def test_a_line_cut_short_still_counts_as_echo_for_a_moment():
    async def check():
        async def cut(audio):
            raise asyncio.TimeoutError                         # it was playing when the wait ran out

        s = make_session(playback=NS(play=cut, stop=AsyncMock(), vc=NS(is_playing=lambda: False), source=None),
                         respond=AsyncMock(return_value="Listen closely, fool."))
        s.active = True
        with contextlib.suppress(Exception):
            await s.answer(1, "hello", s.generation, s.epochs[1], reply_override="Listen closely, fool.")
        assert s.echo_of_own_words("listen closely fool", time.monotonic())
        assert s.said_at["listen closely fool"][1] is not None            # and it is no longer "playing"

    asyncio.run(check())


def _fake_clock(monkeypatch):
    """The session's clock, movable forward: (clock, offset list)."""
    import types

    offset = [0.0]
    clock = types.SimpleNamespace(**{name: getattr(time, name) for name in dir(time) if not name.startswith("_")})
    clock.monotonic = lambda: time.monotonic() + offset[0]
    monkeypatch.setattr(session_module, "time", clock)
    return clock, offset


def test_a_line_still_playing_counts_as_echo():
    async def check():
        playing, finish = asyncio.Event(), asyncio.Event()

        async def play(audio):
            playing.set()
            await finish.wait()
            return True

        s = make_session(playback=NS(play=play, stop=AsyncMock(), vc=NS(is_playing=lambda: False), source=None),
                         respond=AsyncMock(return_value="Try again."))
        s.active = True
        reply = asyncio.create_task(s.answer(1, "hello", s.generation, s.epochs[1]))
        await asyncio.wait_for(playing.wait(), 5)
        assert s.echo_of_own_words("try again", time.monotonic())            # his voice while he says it
        finish.set()
        await reply

    asyncio.run(check())


def test_his_old_words_are_not_loosely_matched_while_he_says_something_else(monkeypatch):
    """The loose match compared what was heard with every line he remembered, however old."""
    clock, offset = _fake_clock(monkeypatch)

    async def check():
        s = make_session(respond=AsyncMock(side_effect=["Whatever you say then, fool.", "Try again."]))
        s.active = True
        await s.answer(1, "hello", s.generation, s.epochs[1])
        offset[0] += 300                                                      # five minutes later
        await s.answer(1, "again", s.generation, s.epochs[1])
        s.state = session_module.State.BOT_SPEAKING                           # while he is speaking
        assert not s.echo_of_own_words("whatever you say then you fool", clock.monotonic())   # someone quoting him
        assert s.echo_of_own_words("try again", clock.monotonic())

    asyncio.run(check())


def test_a_repeat_discord_refused_keeps_the_time_he_really_said_it(monkeypatch):
    import discord

    clock, offset = _fake_clock(monkeypatch)

    async def check():
        refuse = [False]

        async def play(audio):
            if refuse[0]:
                raise discord.ClientException("Not connected to voice.")
            return True

        s = make_session(playback=NS(play=play, stop=AsyncMock(), vc=NS(is_playing=lambda: False), source=None),
                         respond=AsyncMock(side_effect=["Try again.", "Whatever you say, then.", "Try again."]))
        s.active = True
        await s.answer(1, "hello", s.generation, s.epochs[1])
        offset[0] += 300
        await s.answer(1, "again", s.generation, s.epochs[1])
        refuse[0] = True
        with contextlib.suppress(Exception):
            await s.answer(1, "once more", s.generation, s.epochs[1])         # never played
        assert not s.echo_of_own_words("try again", clock.monotonic())        # he said it five minutes ago

    asyncio.run(check())


def test_an_acknowledgement_counts_as_echo_only_just_after_it_played(monkeypatch):
    clock, offset = _fake_clock(monkeypatch)

    async def check():
        s = make_session(respond=AsyncMock(return_value="Whatever you say, then."))
        s.active = True
        s.current_user = 1
        assert await s._speak_interruption_acknowledgement(1, s.generation, s.epochs[1], clock.monotonic(),
                                                           "Tch. Fine.")
        assert s.echo_of_own_words("tch fine", clock.monotonic())             # just said: its echo
        began, stopped = s.said_at["tch fine"]
        assert began < stopped                                                # when it played, from its start
        offset[0] += 300
        await s.answer(1, "again", s.generation, s.epochs[1])                 # he says something else later
        assert not s.echo_of_own_words("tch fine", clock.monotonic())         # someone saying it now is talking

    asyncio.run(check())


def test_a_question_from_someone_else_does_not_push_out_the_credential_warning():
    """Busy answering Kit, Pearl says a password to him and Rook then asks him something: Rook's question used to take
    the only waiting place, and the warning was never said."""
    async def check():
        said = []
        s = make_session(stt=NS(transcribe=AsyncMock(side_effect=lambda pcm, **kw: pcm.decode())),
                         synthesize=AsyncMock(side_effect=lambda uid, text, **kw: said.append(text) or b"a"))
        s.participants = {1, 2, 3}
        s.active = True
        busy = asyncio.get_running_loop().create_future()
        s.response_task = busy                                # answering Kit
        worker = asyncio.create_task(s.transcribe_loop())
        _hear(s, 2, CREDENTIAL + ", Scaramouche")             # Pearl
        await asyncio.sleep(0.2)
        _hear(s, 3, "what time is it, Scaramouche?")          # Rook, right after
        await asyncio.sleep(0.6)
        busy.set_result(None)                                 # Kit's reply ends
        for _ in range(60):
            await asyncio.sleep(0.05)
            if "A reply." in said:
                break
        await _stop(s, worker)
        assert " ".join(said[:-1]) == CREDENTIAL_WARNING      # the warning is said...
        assert said[-1] == "A reply."                         # ...and Rook is still answered after it
        s.respond.assert_awaited_once()
        assert s.respond.await_args.args[0] == 3
        assert not s.owed_warnings

    asyncio.run(check())


def test_an_owed_warning_goes_when_their_data_is_deleted():
    async def check():
        s = make_session(stt=NS(transcribe=AsyncMock(side_effect=lambda pcm, **kw: pcm.decode())))
        s.active = True
        s.response_task = asyncio.get_running_loop().create_future()
        worker = asyncio.create_task(s.transcribe_loop())
        _hear(s, 2, CREDENTIAL + ", Scaramouche")
        await asyncio.sleep(0.3)
        owed = s.owed_warnings[2]
        s.forget_speaker(2)
        await asyncio.wait({owed}, timeout=2)  # bounded: a warning left waiting never ends on its own
        assert owed.cancelled() and not s.owed_warnings
        await _stop(s, worker)

    asyncio.run(check())


def test_an_owed_warning_goes_when_the_call_stops():
    async def check():
        s = make_session(stt=NS(transcribe=AsyncMock(side_effect=lambda pcm, **kw: pcm.decode())))
        s.active = True
        s.response_task = asyncio.get_running_loop().create_future()
        worker = asyncio.create_task(s.transcribe_loop())
        _hear(s, 2, CREDENTIAL + ", Scaramouche")
        await asyncio.sleep(0.3)
        owed = s.owed_warnings[2]
        await s.stop()
        await asyncio.wait({owed}, timeout=2)  # bounded: a warning left waiting never ends on its own
        assert owed.cancelled() and not s.owed_warnings
        await _stop(s, worker)

    asyncio.run(check())


def test_he_owes_one_warning_however_often_it_is_said():
    async def check():
        said = []
        s = make_session(stt=NS(transcribe=AsyncMock(side_effect=lambda pcm, **kw: pcm.decode())),
                         synthesize=AsyncMock(side_effect=lambda uid, text, **kw: said.append(text) or b"a"))
        s.active = True
        busy = asyncio.get_running_loop().create_future()
        s.response_task = busy                                # answering someone
        worker = asyncio.create_task(s.transcribe_loop())
        _hear(s, 2, CREDENTIAL + ", Scaramouche")
        await asyncio.sleep(0.3)
        _hear(s, 2, "my password is hunter3333, Scaramouche")
        await asyncio.sleep(0.3)
        busy.set_result(None)
        for _ in range(40):
            await asyncio.sleep(0.05)
        await _stop(s, worker)
        assert " ".join(said) == CREDENTIAL_WARNING           # said once, not once per line

    asyncio.run(check())


def test_a_warning_owed_during_a_long_reply_is_still_said_after_it(monkeypatch):
    """Waiting as an answer does, the warning went stale 15 seconds after the credential was said, unsaid."""
    clock, offset = _fake_clock(monkeypatch)

    async def check():
        said = []
        s = make_session(stt=NS(transcribe=AsyncMock(side_effect=lambda pcm, **kw: pcm.decode())),
                         synthesize=AsyncMock(side_effect=lambda uid, text, **kw: said.append(text) or b"a"))
        s.active = True
        busy = asyncio.get_running_loop().create_future()
        s.response_task = busy                                # in the middle of a long story
        worker = asyncio.create_task(s.transcribe_loop())
        _hear(s, 2, CREDENTIAL + ", Scaramouche")
        await asyncio.sleep(0.3)
        assert 2 in s.owed_warnings
        offset[0] += 60                                       # the story ends a minute later
        busy.set_result(None)
        for _ in range(40):
            await asyncio.sleep(0.05)
        await _stop(s, worker)
        assert " ".join(said) == CREDENTIAL_WARNING

    asyncio.run(check())


# ── ASTRA's review of 5358a95 ────────────────────────────────────────────────
async def _until_finished(deletion, uid):
    """The deletion runs again by itself once the writes it could not wait for are done: wait for that, briefly. Its
    ledger says COMPLETE a moment before that run has returned (until then a write of theirs is still refused)."""
    for _ in range(500):
        if not await deletion.is_pending(uid) and not deletion.deleting(uid):
            return
        await asyncio.sleep(0.02)


async def _kept_afterwards(deletion, memory, uid):
    """Once their deletion is done, what they say next is theirs again: no deletion owed from before deletes it."""
    async with deletion.writes(uid, deletion.write_epoch(uid)) as may_write:
        assert may_write
        await memory.add_message(uid, 44, "user", "hello again")
    await asyncio.sleep(0.3)
    assert _rows_about((memory.db_path,), uid)


def _held_write(deletion, uid, save=None):
    """A write of theirs under way, admitted before the deletion: (task, started, release)."""
    started, release = asyncio.Event(), asyncio.Event()

    async def write():
        async with deletion.writes(uid, deletion.write_epoch(uid)) as may_write:
            assert may_write
            started.set()
            await release.wait()
            if save:
                await save()

    return asyncio.create_task(write()), started, release


def _memory(tmp_path):
    from memory import Memory

    return Memory("audit", db_path=str(tmp_path / "audit.db"), shared_db_path=str(tmp_path / "shared.db"))


def test_a_rerun_that_fails_stays_queued_and_their_later_messages_start_no_deletion(tmp_path):
    """The deletion runs again once by itself. When that fails it stays queued for a retry, as any deletion does: it
    used to start again at the end of each later write for them (each message they sent)."""
    from privacy_deletion import PrivacyDeletionCoordinator

    async def check():
        memory = _memory(tmp_path)
        await memory.init()
        runs = []

        async def store(uid):
            runs.append(uid)
            if len(runs) == 2:
                raise RuntimeError("store down")            # the rerun fails

        deletion = PrivacyDeletionCoordinator(memory.db_path, {"memory_local": memory.reset_user_local, "store": store})
        deletion.settle_seconds = 0.1
        saver, started, release = _held_write(deletion, 7)
        await started.wait()
        assert (await deletion.run(7)).pending_stage == "writes_in_progress"
        release.set()
        await saver
        for _ in range(250):
            if len(runs) == 2:
                break
            await asyncio.sleep(0.02)
        await asyncio.sleep(0.2)
        assert len(runs) == 2 and await deletion.is_pending(7)   # ran again, failed: queued for a retry
        async with deletion.writes(7, deletion.write_epoch(7)):     # handling their next message
            pass
        await asyncio.sleep(0.3)
        assert len(runs) == 2                                       # ... starts no deletion
        assert (await deletion.run(7)).complete                     # retried
        await _kept_afterwards(deletion, memory, 7)

    asyncio.run(check())


def test_pressing_wipe_twice_while_a_write_holds_the_first_still_ends_complete(tmp_path):
    """Deletions of one person now run one at a time: the second press waits for the first (which leaves the
    deletion queued with writes_in_progress), then runs after it and finishes complete."""
    from privacy_deletion import PrivacyDeletionCoordinator

    async def check():
        memory = _memory(tmp_path)
        await memory.init()
        entered, go, passes = asyncio.Event(), asyncio.Event(), []

        async def slow(uid):
            passes.append(uid)
            if len(passes) == 1:                               # the first press, held in its stages
                entered.set()
                await go.wait()

        deletion = PrivacyDeletionCoordinator(memory.db_path, {"memory_local": memory.reset_user_local, "slow": slow})
        deletion.settle_seconds = 0.1
        saver, started, release = _held_write(deletion, 7)
        await started.wait()
        first = asyncio.create_task(deletion.run(7))           # cannot wait for the write: deletes, stays queued
        await entered.wait()
        release.set()
        await saver
        second = asyncio.create_task(deletion.run(7))          # waits for the first press to finish its turn
        await asyncio.sleep(0.1)
        assert not second.done()
        go.set()
        assert (await first).pending_stage == "writes_in_progress"
        assert (await second).complete
        await _until_finished(deletion, 7)
        assert not await deletion.is_pending(7)
        await _kept_afterwards(deletion, memory, 7)

    asyncio.run(check())


def test_a_deferred_deletion_that_fails_a_stage_runs_every_stage_again(tmp_path):
    """While a write may still save, no stage counts as done: this deletion failed a later stage, the write then
    saved into what an earlier stage had cleared, and the next run skipped that stage."""
    from privacy_deletion import PrivacyDeletionCoordinator

    async def check():
        memory = _memory(tmp_path)
        await memory.init()
        failing = [True]

        async def store(uid):
            if failing:
                failing.clear()
                raise RuntimeError("store down")

        deletion = PrivacyDeletionCoordinator(memory.db_path, {"memory_local": memory.reset_user_local, "store": store})
        deletion.settle_seconds = 0.1
        saver, started, release = _held_write(
            deletion, 7, lambda: memory.add_message(7, 44, "user", "said just before the deletion"))
        await started.wait()
        assert not (await deletion.run(7)).complete           # "store" failed
        release.set()
        await saver                                            # the save lands in what "memory_local" cleared
        await _until_finished(deletion, 7)
        assert not await deletion.is_pending(7)
        assert _rows_about((memory.db_path,), 7) == {}

    asyncio.run(check())


def test_a_deferred_deletion_deletes_now_what_an_earlier_attempt_had_cleared_too(tmp_path):
    """"Wiped" is true when it says so: a deletion that cannot wait for a write runs every stage at once, also one an
    earlier failed attempt had finished (something saved since, by a path that does not wait for deletions)."""
    from privacy_deletion import PrivacyDeletionCoordinator

    async def check():
        memory = _memory(tmp_path)
        await memory.init()
        failing = [True]

        async def store(uid):
            if failing:
                failing.clear()
                raise RuntimeError("store down")

        deletion = PrivacyDeletionCoordinator(memory.db_path, {"memory_local": memory.reset_user_local, "store": store})
        deletion.settle_seconds = 0.1
        assert not (await deletion.run(7)).complete           # an earlier attempt: "memory_local" done, then failed
        await memory.add_message(7, 44, "user", "saved since")
        saver, started, release = _held_write(deletion, 7)
        await started.wait()
        assert (await deletion.run(7)).pending_stage == "writes_in_progress"   # the retry, a write under way
        assert _rows_about((memory.db_path,), 7) == {}         # deleted now, not only once it runs again
        release.set()
        await saver
        await _until_finished(deletion, 7)
        assert not await deletion.is_pending(7)

    asyncio.run(check())


def test_a_write_still_running_when_the_deletion_stops_waiting_is_deleted_once_it_is_done(tmp_path):
    """The deletion waited five seconds for a save already under way, then deleted and reported COMPLETE while that
    save could still write; once it did, the deleted message was back."""
    from memory import Memory
    from privacy_deletion import PrivacyDeletionCoordinator

    async def check():
        memory = Memory("audit", db_path=str(tmp_path / "audit.db"), shared_db_path=str(tmp_path / "shared.db"))
        await memory.init()
        await memory.add_message(7, 44, "user", "an older line")
        deletion = PrivacyDeletionCoordinator(memory.db_path, {"memory_local": memory.reset_user_local})
        deletion.settle_seconds = 0.2                      # its five seconds, shortened
        writing, finish = asyncio.Event(), asyncio.Event()

        async def slow_save():
            async with deletion.writes(7, deletion.write_epoch(7)) as may_write:
                assert may_write
                writing.set()
                await finish.wait()                        # held well past the deletion's wait
                await memory.add_message(7, 44, "user", "said just before the deletion")

        saver = asyncio.create_task(slow_save())
        await writing.wait()
        result = await deletion.run(7)
        assert not result.complete and result.pending_stage == "writes_in_progress"
        assert await deletion.is_pending(7)                # still queued: nothing new is made for them meanwhile
        assert _rows_about((memory.db_path,), 7) == {}     # what was there is gone already
        finish.set()
        await saver                                        # the held save lands...
        await _until_finished(deletion, 7)                 # ...and the deletion runs again by itself
        assert not await deletion.is_pending(7)
        assert _rows_about((memory.db_path,), 7) == {}

    asyncio.run(check())


def test_a_write_that_ends_while_the_deletion_runs_is_deleted_too(tmp_path):
    from memory import Memory
    from privacy_deletion import PrivacyDeletionCoordinator

    async def check():
        memory = Memory("audit", db_path=str(tmp_path / "audit.db"), shared_db_path=str(tmp_path / "shared.db"))
        await memory.init()
        finish, saved = asyncio.Event(), asyncio.Event()

        async def wipe(uid):
            await memory.reset_user_local(uid)
            finish.set()                                   # the held save goes ahead while the deletion still runs
            await saved.wait()

        deletion = PrivacyDeletionCoordinator(memory.db_path, {"memory_local": wipe})
        deletion.settle_seconds = 0.1
        writing = asyncio.Event()

        async def slow_save():
            async with deletion.writes(7, deletion.write_epoch(7)):
                writing.set()
                await finish.wait()
                await memory.add_message(7, 44, "user", "said just before the deletion")
            saved.set()

        saver = asyncio.create_task(slow_save())
        await writing.wait()
        result = await deletion.run(7)
        assert result.pending_stage == "writes_in_progress"   # it deleted while that save was still under way
        await saver
        await _until_finished(deletion, 7)
        assert not await deletion.is_pending(7)
        assert _rows_about((memory.db_path,), 7) == {}
        await _kept_afterwards(deletion, memory, 7)

    asyncio.run(check())


def test_a_write_that_ends_while_the_deletion_runs_starts_no_second_one_beside_it(tmp_path):
    """The deletion still running runs again itself once it is done. A second one started beside it, when the write
    ended, could leave the deletion owing a rerun that then deleted what they said next."""
    from privacy_deletion import PrivacyDeletionCoordinator

    async def check():
        memory = _memory(tmp_path)
        await memory.init()
        runs, hold = [], asyncio.Event()

        async def wipe(uid):
            runs.append(uid)
            await memory.reset_user_local(uid)
            if len(runs) == 1:
                await hold.wait()                          # the first deletion is still deleting

        deletion = PrivacyDeletionCoordinator(memory.db_path, {"memory_local": wipe})
        deletion.settle_seconds = 0.1
        write, started, release = _held_write(deletion, 7)
        await started.wait()
        first = asyncio.create_task(deletion.run(7))
        while not runs:
            await asyncio.sleep(0.01)
        release.set()
        await write                                        # the write it could not wait for ends meanwhile
        await asyncio.sleep(0.2)
        assert len(runs) == 1                              # nothing runs beside it
        hold.set()
        assert (await first).pending_stage == "writes_in_progress"
        await _until_finished(deletion, 7)                 # it runs again once it is done
        assert len(runs) == 2 and not await deletion.is_pending(7)
        await _kept_afterwards(deletion, memory, 7)

    asyncio.run(check())


@pytest.mark.parametrize("finished", [True, False])
def test_the_wipe_button_answers_at_once_and_says_when_the_rest_follows_by_itself(runtime, monkeypatch, finished):
    """Discord drops a button answer that takes more than three seconds, and the deletion may wait five for a save
    already under way: the button now acknowledges first."""
    async def check():
        order = []
        result = NS(complete=finished, pending_stage="" if finished else "writes_in_progress", request_id="r1")

        async def run(uid):
            order.append("run")
            return result

        monkeypatch.setattr(runtime, "PRIVACY_DELETION", NS(run=run))
        view = runtime.ResetView(7)
        interaction = NS(
            user=NS(id=7),
            response=NS(defer=AsyncMock(side_effect=lambda *a, **k: order.append("defer")),
                        is_done=lambda: "defer" in order, edit_message=AsyncMock(), send_message=AsyncMock()),
            edit_original_response=AsyncMock(),
            followup=NS(send=AsyncMock()),
        )
        await view.confirm.callback(interaction)
        assert order == ["defer", "run"]
        content = interaction.edit_original_response.call_args.kwargs["content"]
        if finished:
            assert content in {"...Gone. Good.", "Erased.", "Wiped."} and view.confirm.disabled
        else:
            assert "again by itself" in content                # not "press retry after the subsystem recovers"

    asyncio.run(check())


def test_a_wipe_that_fails_after_the_button_answered_still_says_so(runtime, monkeypatch):
    """Once answered, the failure notice goes as a follow-up: a second answer to the same press is refused."""
    async def check():
        async def run(uid):
            raise RuntimeError("database is locked")

        monkeypatch.setattr(runtime, "PRIVACY_DELETION", NS(run=run))
        monkeypatch.setattr(runtime, "log_error", lambda *a, **k: None)
        answered = []
        interaction = NS(
            user=NS(id=7),
            response=NS(defer=AsyncMock(side_effect=lambda *a, **k: answered.append(True)),
                        is_done=lambda: bool(answered),
                        send_message=AsyncMock(side_effect=RuntimeError("already answered"))),
            edit_original_response=AsyncMock(),
            followup=NS(send=AsyncMock()),
        )
        await runtime.ResetView(7).confirm.callback(interaction)
        interaction.followup.send.assert_awaited_once()
        assert "did not finish cleanly" in interaction.followup.send.call_args.args[0]
        assert interaction.followup.send.call_args.kwargs.get("ephemeral")

    asyncio.run(check())


def test_a_voice_reply_held_up_before_saving_their_profile_brings_nothing_back(monkeypatch, tmp_path):
    """Paused in upsert_user after the privacy check, a voice reply recreated their users, user_preferences and
    shared_users rows after their deletion had finished, and still passed their words to the reply generator."""
    from memory import Memory
    from privacy_deletion import PrivacyDeletionCoordinator

    async def check():
        service, ctx, _ = _started_voice(monkeypatch)
        memory = Memory("audit", db_path=str(tmp_path / "audit.db"), shared_db_path=str(tmp_path / "shared.db"))
        await memory.init()
        await memory.upsert_user(1, "test", "Test")
        deletion = PrivacyDeletionCoordinator(memory.db_path, {
            "memory_local": memory.reset_user_local, "memory_shared": memory.reset_user_shared,
        })
        deletion.settle_seconds = 0.2
        service.privacy = deletion
        upserting, go_on = asyncio.Event(), asyncio.Event()
        real_upsert = memory.upsert_user

        async def held_upsert(*args, **kwargs):
            upserting.set()
            await go_on.wait()
            return await real_upsert(*args, **kwargs)

        try:
            await service.command(ctx, "start")
            service.mem = memory
            memory.upsert_user = held_upsert
            session = service.sessions[5]
            reply = asyncio.create_task(session.respond(1, "Scaramouche, my secret plan is to win.", "Voice context"))
            await upserting.wait()
            await deletion.run(1)
            paths = (memory.db_path, memory.shared_db_path)
            assert _rows_about(paths, 1) == {}               # their data is gone
            go_on.set()
            assert await reply == ""                          # the reply is dropped...
            service.respond.assert_not_awaited()              # ...before their words reach the reply generator
            await _until_finished(deletion, 1)
            assert not await deletion.is_pending(1)
            assert _rows_about(paths, 1) == {}                # and their account was not made again
        finally:
            await service.close()
            await service.bot.close()

    asyncio.run(check())


def test_effects_decided_after_their_deletion_save_nothing(runtime, monkeypatch, tmp_path):
    """The 4% inside-joke check: its classifier answered after their deletion had finished, and the joke was saved
    locally and in the shared database. The nicknames and the callback memory beside it went the same way."""
    from interaction_policy import InteractionContext
    from memory import Memory
    from privacy_deletion import PrivacyDeletionCoordinator

    async def check():
        memory = Memory("audit", db_path=str(tmp_path / "audit.db"), shared_db_path=str(tmp_path / "shared.db"))
        await memory.init()
        await memory.upsert_user(7, "seven", "Seven")
        deletion = PrivacyDeletionCoordinator(memory.db_path, {
            "memory_local": memory.reset_user_local, "memory_shared": memory.reset_user_shared,
        })
        monkeypatch.setattr(runtime, "mem", memory)
        monkeypatch.setattr(runtime, "PRIVACY_DELETION", deletion)
        monkeypatch.setattr(runtime.random, "random", lambda: 0.0)          # every optional effect comes up
        classifying, answer = asyncio.Event(), asyncio.Event()

        async def classifier(prompt, max_tokens=200, *, still=None):
            classifying.set()
            await answer.wait()
            return "YES" if "inside joke" in prompt else "Little Menace"

        monkeypatch.setattr(runtime, "qai", classifier)
        interaction = InteractionContext(user_id=7, channel_id=44)
        interaction.privacy_epoch = deletion.write_epoch(7)
        user = {"affection": 60, "mood": -9, "conflict_open": True, "conflict_summary": "the broken promise"}
        prepared = NS(user_id=7, channel_id=44, user=user,
                      content="that time you fell into the fountain was legendary")
        effects = asyncio.create_task(
            runtime._apply_post_response_effects(NS(author=NS(display_name="Seven")), interaction, prepared)
        )
        await classifying.wait()
        assert (await deletion.run(7)).complete
        paths = (memory.db_path, memory.shared_db_path)
        assert _rows_about(paths, 7) == {}
        await memory.upsert_user(7, "seven", "Seven")  # they talk again afterwards: an account of theirs, new
        answer.set()
        await effects
        assert set(_rows_about(paths, 7)) == {"users", "shared_users"}   # the new account: no joke came back
        user = await memory.get_user(7)
        assert not (user.get("affection_nick") or user.get("grudge_nick") or user.get("callback_memory"))

    asyncio.run(check())


def _dispatching(runtime, monkeypatch, memory, deletion, routed):
    """The real _dispatch_message with what it calls out to stubbed: messages from person 7 go to `routed`."""
    monkeypatch.setattr(runtime.bot._connection, "user", NS(id=999, bot=True), raising=False)
    monkeypatch.setattr(runtime, "mem", memory)
    monkeypatch.setattr(runtime, "PRIVACY_DELETION", deletion)
    monkeypatch.setattr(runtime.bot, "get_context",
                        AsyncMock(return_value=NS(command=None, prefix=None, invoked_with=None, valid=False)))
    monkeypatch.setattr(runtime, "VOICE_COMMANDS",
                        NS(maybe_leave=AsyncMock(return_value=False), maybe_join=AsyncMock(return_value=False)))
    monkeypatch.setattr(runtime, "HOME", NS(natural_proposal=AsyncMock(return_value=None)))
    monkeypatch.setattr(runtime, "_interaction_session", AsyncMock(return_value=("", None)))
    monkeypatch.setattr(runtime, "_on_message_routed", routed)


def test_a_message_while_a_deletion_waits_is_refused_as_during_a_pending_one(runtime, monkeypatch, tmp_path):
    """In its first seconds, while it waits for a write already under way, a deletion is not recorded as pending
    yet: a message then was answered like any other."""
    from privacy_deletion import PrivacyDeletionCoordinator
    from test_audit_fixes import _guild_message

    async def check():
        memory = _memory(tmp_path)
        await memory.init()
        deletion = PrivacyDeletionCoordinator(memory.db_path, {"memory_local": memory.reset_user_local})
        deletion.settle_seconds = 5.0
        routed = AsyncMock()
        _dispatching(runtime, monkeypatch, memory, deletion, routed)
        saver, started, release = _held_write(deletion, 7)
        await started.wait()
        wiping = asyncio.create_task(deletion.run(7))
        await asyncio.sleep(0.05)
        assert not await deletion.is_pending(7)              # waiting: nothing recorded yet
        runtime._processed_msgs.discard(8102)
        message = _guild_message(runtime, 8102, "Scaramouche, remember my plan", mentions=[runtime.bot._connection.user])
        await runtime._dispatch_message(message)
        routed.assert_not_awaited()
        assert "deletion is still pending" in message.reply.call_args.args[0]
        release.set()
        await saver
        assert (await wiping).complete

    asyncio.run(check())


def test_a_message_whose_handling_failed_holds_up_no_later_deletion(runtime, monkeypatch, tmp_path):
    """Its write ends with the handling, also when that fails: an error kept with its traceback (as by a log
    handler) used to keep the write open, and every later deletion of theirs waited for it and stayed unfinished."""
    from privacy_deletion import PrivacyDeletionCoordinator
    from test_audit_fixes import _guild_message

    async def check():
        memory = _memory(tmp_path)
        await memory.init()
        deletion = PrivacyDeletionCoordinator(memory.db_path, {"memory_local": memory.reset_user_local})
        deletion.settle_seconds = 0.2

        async def routed(message, interaction):
            raise RuntimeError("the reply failed")

        _dispatching(runtime, monkeypatch, memory, deletion, routed)
        runtime._processed_msgs.discard(8103)
        message = _guild_message(runtime, 8103, "Scaramouche, hi", mentions=[runtime.bot._connection.user])
        with pytest.raises(RuntimeError) as failed:
            await runtime._dispatch_message(message)
        assert (await deletion.run(7)).complete, failed.value

    asyncio.run(check())


@pytest.mark.parametrize("another_write", [False, True])
def test_the_deletion_runs_again_only_once_no_write_of_theirs_is_under_way(tmp_path, another_write):
    """Not while the write it could not wait for still runs, nor when another write of theirs began just as it was
    about to run again: it waits for those instead of running, and deferring, once more."""
    from privacy_deletion import PrivacyDeletionCoordinator

    async def check():
        memory = _memory(tmp_path)
        await memory.init()
        passes = []

        async def count(uid):
            passes.append(uid)

        deletion = PrivacyDeletionCoordinator(memory.db_path, {"memory_local": memory.reset_user_local, "count": count})
        deletion.settle_seconds = 0.1
        started, first, second = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def write():
            async with deletion.writes(7, deletion.write_epoch(7)):
                started.set()
                await first.wait()
            if another_write:
                async with deletion.writes(7, deletion.write_epoch(7)):   # begins right as the first ends
                    await second.wait()

        writing = asyncio.create_task(write())
        await started.wait()
        assert (await deletion.run(7)).pending_stage == "writes_in_progress"
        await asyncio.sleep(0.4)                                # the write runs on, longer than the deletion waits
        first.set()
        await asyncio.sleep(0.4)
        second.set()
        await writing
        await _until_finished(deletion, 7)
        assert not await deletion.is_pending(7)
        assert len(passes) == 2                                 # once while it was under way, once after

    asyncio.run(check())


def test_whatever_handling_their_message_saves_is_deleted_with_their_data(runtime, monkeypatch, tmp_path):
    """Every part of answering a message counts for the deletion, not only the saves that check for one: what a
    deletion could not wait for is deleted again once the message has been handled."""
    from memory import Memory
    from privacy_deletion import PrivacyDeletionCoordinator
    from test_audit_fixes import _guild_message

    async def check():
        memory = Memory("audit", db_path=str(tmp_path / "audit.db"), shared_db_path=str(tmp_path / "shared.db"))
        await memory.init()
        deletion = PrivacyDeletionCoordinator(memory.db_path, {
            "memory_local": memory.reset_user_local, "memory_shared": memory.reset_user_shared,
        })
        deletion.settle_seconds = 0.2
        monkeypatch.setattr(runtime.bot._connection, "user", NS(id=999, bot=True), raising=False)
        monkeypatch.setattr(runtime, "mem", memory)
        monkeypatch.setattr(runtime, "PRIVACY_DELETION", deletion)
        monkeypatch.setattr(runtime.bot, "get_context",
                            AsyncMock(return_value=NS(command=None, prefix=None, invoked_with=None, valid=False)))
        monkeypatch.setattr(runtime, "VOICE_COMMANDS",
                            NS(maybe_leave=AsyncMock(return_value=False), maybe_join=AsyncMock(return_value=False)))
        monkeypatch.setattr(runtime, "HOME", NS(natural_proposal=AsyncMock(return_value=None)))
        monkeypatch.setattr(runtime, "_interaction_session", AsyncMock(return_value=("", None)))
        handling, finish = asyncio.Event(), asyncio.Event()

        async def routed(message, interaction):
            handling.set()
            await finish.wait()                                      # a slow reply
            await memory.add_message(7, 20, "user", message.content)  # a save that never checks for a deletion

        monkeypatch.setattr(runtime, "_on_message_routed", routed)
        runtime._processed_msgs.discard(8101)
        message = _guild_message(runtime, 8101, "Scaramouche, my secret plan is to win",
                                 mentions=[runtime.bot._connection.user])
        dispatch = asyncio.create_task(runtime._dispatch_message(message))
        await handling.wait()
        assert not (await deletion.run(7)).complete                  # it leaves the rest until the message is handled
        finish.set()
        await dispatch
        await _until_finished(deletion, 7)
        assert not await deletion.is_pending(7)
        assert _rows_about((memory.db_path, memory.shared_db_path), 7) == {}

    asyncio.run(check())


def _a_line_playing(respond_with):
    """A session in the middle of saying `respond_with` to Kit, and the event that lets it finish."""
    playing, finish = asyncio.Event(), asyncio.Event()

    async def play(audio):
        playing.set()
        await finish.wait()
        return True

    s = make_session(playback=NS(play=play, stop=AsyncMock(), vc=NS(is_playing=lambda: False), source=None),
                     respond=AsyncMock(return_value=respond_with))
    s.active = True
    return s, playing, finish


def test_their_words_transcribed_late_are_not_taken_for_the_line_he_began_since():
    """Transcription can come in after he has begun his next line. Pearl said those words before he began it, so they
    are not its echo: only the end of each line was compared with when someone spoke, and a line still playing
    matched any transcript at all (ASTRA, 5358a95)."""
    async def check():
        s, playing, finish = _a_line_playing("Whatever you say then, fool.")
        s.stt = NS(transcribe=AsyncMock(side_effect=["Whatever you say then, fool.", "Whatever you say then, you fool.",
                                                     "Whatever you say then, fool."]))
        reply = asyncio.create_task(s.answer(1, "hello", s.generation, s.epochs[1]))
        await asyncio.wait_for(playing.wait(), 5)
        began = s.said_at["whatever you say then fool"][0]
        worker = asyncio.create_task(s.transcribe_loop())

        async def heard(count):
            for _ in range(250):
                if s.metrics["stt_success"] >= count:
                    return
                await asyncio.sleep(0.02)

        try:
            s.enqueue(Utterance(2, b"pcm", began - 4, began - 1))        # said before his line began: exactly
            s.enqueue(Utterance(2, b"pcm", began - 4, began - 1))        # ... and loosely
            await heard(2)
            assert s.metrics["stt_success"] == 2
            assert s.metrics["echo_dropped"] == 0
            s.enqueue(Utterance(2, b"pcm", began + 0.1, began + 1.5))    # her microphone picking it up as it plays
            await heard(3)
            assert s.metrics["echo_dropped"] == 1
        finally:
            finish.set()
            worker.cancel()
            await asyncio.gather(worker, reply, return_exceptions=True)

    asyncio.run(check())


def test_only_audio_during_a_line_or_just_after_it_can_be_its_echo():
    """Each line against when the caller's audio began and ended, with the three seconds after it stops."""
    async def check():
        s, playing, finish = _a_line_playing("Whatever you say then, fool.")
        reply = asyncio.create_task(s.answer(1, "hello", s.generation, s.epochs[1]))
        await asyncio.wait_for(playing.wait(), 5)
        line = "whatever you say then fool"
        began = s.said_at[line][0]
        assert not s.echo_of_own_words(line, began - 4, began - 1)                         # before it: exactly
        assert not s.echo_of_own_words("whatever you say then you fool", began - 4, began - 1)   # ... or loosely
        assert s.echo_of_own_words(line, began - 0.5, began + 0.5)                         # running into it
        assert s.echo_of_own_words("whatever you say then you fool", began + 0.1, began + 1)
        finish.set()
        await reply
        stopped = s.said_at[line][1]
        assert s.echo_of_own_words(line, stopped + 2, stopped + 3)                         # just after it
        assert not s.echo_of_own_words(line, stopped + 4, stopped + 5)                     # later: talking
        assert not s.echo_of_own_words("whatever you say then you fool", stopped + 1, stopped + 2)  # loosely: only during

    asyncio.run(check())


def test_a_loose_match_counts_only_for_speech_heard_while_he_spoke():
    """Exact repeats count for three seconds after a line; a loose match only while he was speaking. Whether he was
    speaking used to be read from his state when the transcript came in: a later line playing by then counted."""
    async def check():
        s = make_session()
        s.remember_said("whatever you say then fool", 100.0, 102.0)
        s.remember_said("try again", 106.0, None)                     # playing now
        s.state = session_module.State.BOT_SPEAKING
        assert s.echo_of_own_words("whatever you say then fool", 103.0, 104.0)          # exactly, just after
        assert not s.echo_of_own_words("whatever you say then you fool", 103.0, 104.0)  # loosely, not while he spoke
        assert s.echo_of_own_words("whatever you say then you fool", 101.0, 103.0)      # loosely, while he spoke

    asyncio.run(check())


def test_while_he_says_one_line_someone_loosely_quoting_an_older_one_is_talking():
    """The loose match compares what was heard only with the lines it could be the echo of, not with every line he
    remembers."""
    async def check():
        s = make_session()
        s.remember_said("whatever you say then fool", 100.0, 102.0)
        s.remember_said("try again", 106.0, None)                     # playing now
        assert not s.echo_of_own_words("whatever you say then you fool", 107.0, 109.0)  # quoting the older line
        assert s.echo_of_own_words("try again", 107.0, 109.0)

    asyncio.run(check())


# ── ASTRA's review of 4868b64 ────────────────────────────────────────────────
@pytest.mark.parametrize("lookup", ["synthesize", "mood_of"])
def test_voicing_a_reply_held_up_reading_their_profile_brings_nothing_back(monkeypatch, tmp_path, lookup):
    """Voicing a line, and choosing how long a reply may be, read their profile with get_user(), which inserts a
    preferences row: paused there while their deletion finished, it made that row again, and the reply made from
    their words still went to the voice provider."""
    from privacy_deletion import PrivacyDeletionCoordinator

    async def check():
        service, ctx, _ = _started_voice(monkeypatch)
        memory = _memory(tmp_path)
        await memory.init()
        await memory.upsert_user(1, "test", "Test")
        deletion = PrivacyDeletionCoordinator(memory.db_path, {
            "memory_local": memory.reset_user_local, "memory_shared": memory.reset_user_shared,
        })
        service.privacy = deletion
        reading, go_on = asyncio.Event(), asyncio.Event()
        real_preferences = memory.get_user_preferences

        async def held_preferences(*args, **kwargs):
            reading.set()
            await go_on.wait()
            return await real_preferences(*args, **kwargs)

        try:
            await service.command(ctx, "start")
            session = service.sessions[5]
            service.mem = memory
            memory.get_user_preferences = held_preferences
            if lookup == "synthesize":
                task = asyncio.create_task(session.synthesize(1, "So your secret plan is to win. Bold."))
            else:
                task = asyncio.create_task(session.mood_of(1))
            await reading.wait()
            assert (await deletion.run(1)).complete
            paths = (memory.db_path, memory.shared_db_path)
            assert _rows_about(paths, 1) == {}
            go_on.set()
            await task
            assert _rows_about(paths, 1) == {}                 # their preferences were not made again
            service.tts.assert_not_awaited()                    # and nothing was voiced for them after it
        finally:
            await service.close()
            await service.bot.close()

    asyncio.run(check())


def test_the_call_follows_the_deletion_epoch_of_the_bot_it_runs_in(monkeypatch, tmp_path):
    from privacy_deletion import PrivacyDeletionCoordinator

    async def check():
        service, ctx, _ = _started_voice(monkeypatch)
        deletion = PrivacyDeletionCoordinator(str(tmp_path / "ledger.db"), {})
        service.privacy = deletion
        try:
            await service.command(ctx, "start")
            session = service.sessions[5]
            assert session.privacy_epoch(1) == deletion.write_epoch(1)
            deletion._epochs[1] += 1                             # a deletion of theirs started
            assert session.privacy_epoch(1) == deletion.write_epoch(1) == 1
        finally:
            await service.close()
            await service.bot.close()

    asyncio.run(check())


@pytest.mark.parametrize("when", ["while the reply is made", "while the voice provider is busy",
                                  "while the reply generator is busy",
                                  "while the reply generator is busy, after he reacted to being cut off",
                                  "while the voice provider is busy, before he reacts to being cut off"])
def test_a_reply_to_their_words_from_before_their_deletion_is_not_voiced_after_it(tmp_path, when):
    """The deletion drops what is being made for them only once it reaches its voice step, and a reply or a line
    waiting for its provider read the deletion epoch only when its turn came: what was made from their words went to
    the voice provider after their deletion had finished. It is dropped quietly, not reported as a voice failure."""
    from privacy_deletion import PrivacyDeletionCoordinator

    async def check():
        memory = _memory(tmp_path)
        await memory.init()
        deletion = PrivacyDeletionCoordinator(memory.db_path, {"memory_local": memory.reset_user_local})
        voiced, asked = [], []

        async def respond(uid, text, context, **kw):
            asked.append(text)
            if when == "while the reply is made":
                assert (await deletion.run(uid)).complete
            return "So your secret plan is to win. Bold. Tell me the rest."

        async def synthesize(uid, text, **kw):
            voiced.append(text)
            return b"audio"

        s = make_session(respond=respond, synthesize=synthesize, privacy_epoch=deletion.write_epoch)
        s.active = True
        if "cut off" in when:                                     # they cut him off: he reacts while the reply is made
            s.interruption = {"user_id": 1, "progress": 0.5, "was_speaking": True,
                              "playback_stopped_at": time.monotonic()}
        busy = s.provider_slots["llm" if "reply generator" in when else "tts"]
        if when != "while the reply is made":
            await busy.acquire()                                  # an earlier job still has the provider
        # (no "secret" when he reacts: a line that may ask for real help gets no reaction first)
        said = "my plan is to win" if "cut off" in when else "my secret plan is to win"
        answer = asyncio.create_task(s.answer(1, said, s.generation, s.epochs[1]))
        await asyncio.sleep(0.05)
        if when != "while the reply is made":
            assert (await deletion.run(1)).complete               # their deletion runs while this one waits
            busy.release()
        await answer
        if "after he reacted" in when:                            # his reaction, voiced before their deletion, only
            assert len(voiced) == 1 and voiced[0] in session_module._INTERRUPTION_LINES
        else:
            assert voiced == []
        if "cut off" in when:
            assert s.metrics["interrupt_ack_attempted"] == 1
        # dropped as out of date: not taken for an empty reply or for a reaction that could not be voiced
        assert s.metrics["dropped_stale_jobs"] == 1
        assert not s.metrics["empty_response"] and not s.metrics["interrupt_ack_unavailable"]
        if "reply generator" in when:
            assert asked == []                                    # their words did not go on to the generator either
        s.notify.assert_not_awaited()
        assert not s.metrics["response_or_playback_unavailable"]

    asyncio.run(check())


@pytest.mark.parametrize("text, wipe", [("!forget pizza", False), ("!forget\npizza", False), ("!forget   pizza night", False),
                                        ("!forget all", True), ("!forget", True), ("!forget  Everything ", True)])
def test_forgetting_one_topic_during_their_deletion_makes_nothing_again(runtime, monkeypatch, tmp_path, text, wipe):
    """!forget <topic> sets up their profile first (_setup): sent while their deletion ran, past its final memory
    resets, it made their users, user_preferences and shared_users rows again, and the deletion then reported
    COMPLETE with them left behind. During a deletion only the whole wipe is offered (its button retries it)."""
    from privacy_deletion import PrivacyDeletionCoordinator
    from test_audit_fixes import _guild_message

    async def check():
        memory = _memory(tmp_path)
        await memory.init()
        await memory.upsert_user(7, "user", "User")
        holding, go_on = asyncio.Event(), asyncio.Event()

        async def later_stage(uid):
            holding.set()
            await go_on.wait()

        deletion = PrivacyDeletionCoordinator(memory.db_path, {
            "memory_local": memory.reset_user_local, "memory_shared": memory.reset_user_shared, "later": later_stage,
        })
        routed = AsyncMock()
        _dispatching(runtime, monkeypatch, memory, deletion, routed)
        for store in ("TAROT_STORE", "CHAOS", "PC", "WORLD", "self_store"):
            monkeypatch.setattr(runtime, store, NS(forget=AsyncMock(return_value=0), require_forget=AsyncMock(),
                                                   forget_user_matches=AsyncMock(return_value={})))
        monkeypatch.setattr(runtime, "VOICE_CONVERSATION", NS(features=NS(forget_user=AsyncMock()),
                                                              forget_call_lines=AsyncMock()))
        message = _guild_message(runtime, 8104, text)
        ctx = NS(command=runtime.bot.get_command("forget"), prefix="!", invoked_with="forget", valid=True,
                 author=message.author, channel=message.channel, guild=message.guild, message=message,
                 send=AsyncMock(), reply=AsyncMock())
        monkeypatch.setattr(runtime.bot, "get_context", AsyncMock(return_value=ctx))
        topic = (text.split(None, 1)[1:] or [None])[0]

        async def invoke(c):                                   # discord.py would hand the forget command its topic
            await c.command.callback(c, topic=topic)

        monkeypatch.setattr(runtime.bot, "invoke", AsyncMock(side_effect=invoke))
        wiping = asyncio.create_task(deletion.run(7))
        await holding.wait()                                   # past the final memory resets
        runtime._processed_msgs.discard(8104)
        await runtime._dispatch_message(message)
        go_on.set()
        assert (await wiping).complete
        assert _rows_about((memory.db_path, memory.shared_db_path), 7) == {}
        if wipe:
            assert isinstance(ctx.send.call_args.kwargs["view"], runtime.ResetView)   # the whole wipe is offered
        else:
            assert "deletion is still pending" in message.reply.call_args.args[0]
            runtime.bot.invoke.assert_not_awaited()

    asyncio.run(check())


def _press(view):
    """Press the wipe button as its owner (person 7): the interaction it was answered through."""
    interaction = NS(user=NS(id=7), response=NS(defer=AsyncMock(), is_done=lambda: True, send_message=AsyncMock()),
                     edit_original_response=AsyncMock(), followup=NS(send=AsyncMock()))
    return interaction, view.confirm.callback(interaction)


def test_an_old_retry_button_deletes_nothing_said_after_its_wipe_finished(runtime, monkeypatch, tmp_path):
    """A wipe that had to wait for a save shows Retry Pending Wipe and finishes by itself. Pressed afterwards, the
    still-visible button started a new deletion: what they had said since disappeared."""
    import sqlite3

    from privacy_deletion import PrivacyDeletionCoordinator

    async def check():
        memory = _memory(tmp_path)
        await memory.init()
        await memory.add_message(7, 44, "user", "my secret plan is to win")
        deletion = PrivacyDeletionCoordinator(memory.db_path, {
            "memory_local": memory.reset_user_local, "memory_shared": memory.reset_user_shared,
        })
        deletion.settle_seconds = 0.1
        monkeypatch.setattr(runtime, "PRIVACY_DELETION", deletion)
        saver, started, release = _held_write(deletion, 7)
        await started.wait()
        view = runtime.ResetView(7)
        first, pressing = _press(view)
        await pressing
        assert "again by itself" in first.edit_original_response.call_args.kwargs["content"]
        assert view.confirm.label == "↻ Retry Pending Wipe" and not view.confirm.disabled
        release.set()
        await saver
        await _until_finished(deletion, 7)                     # it ran again by itself and finished
        assert not await deletion.is_pending(7)
        async with deletion.writes(7, deletion.write_epoch(7)) as may_write:
            assert may_write
            await memory.add_message(7, 44, "user", "hello again")      # said after the wipe
        again, pressing = _press(view)
        await pressing
        assert _rows_about((memory.db_path,), 7)                # still there
        with sqlite3.connect(memory.db_path) as db:
            jobs = db.execute("SELECT status FROM privacy_deletion_jobs WHERE user_id=7").fetchall()
        assert jobs == [("COMPLETE",)]                          # no second deletion
        assert view.confirm.disabled
        assert "already" in again.edit_original_response.call_args.kwargs["content"].lower()

    asyncio.run(check())


def test_a_retry_button_still_retries_its_own_unfinished_wipe(runtime, monkeypatch, tmp_path):
    """While the deletion it started is still unfinished (a stage failed), the button retries that same request."""
    import sqlite3

    from privacy_deletion import PrivacyDeletionCoordinator

    async def check():
        memory = _memory(tmp_path)
        await memory.init()
        await memory.add_message(7, 44, "user", "my secret plan is to win")
        failing = [True]

        async def flaky(uid):
            if failing[0]:
                raise RuntimeError("the store is down")

        deletion = PrivacyDeletionCoordinator(memory.db_path, {"flaky": flaky, "memory_local": memory.reset_user_local})
        monkeypatch.setattr(runtime, "PRIVACY_DELETION", deletion)
        view = runtime.ResetView(7)
        first, pressing = _press(view)
        await pressing
        assert "remains queued" in first.edit_original_response.call_args.kwargs["content"]
        failing[0] = False
        again, pressing = _press(view)
        await pressing
        assert view.confirm.disabled and not _rows_about((memory.db_path,), 7)
        with sqlite3.connect(memory.db_path) as db:
            jobs = db.execute("SELECT status FROM privacy_deletion_jobs WHERE user_id=7").fetchall()
        assert jobs == [("COMPLETE",)]                          # the same request, finished

    asyncio.run(check())


def test_the_end_of_their_speech_not_the_silence_after_it_decides_what_is_echo():
    """The segmenter closes an utterance once 600 ms pass without audio, and that moment was taken for when their
    speech ended: words they finished before he began a line counted as its echo (ASTRA, 4868b64: the caller from
    10.00 to 10.38, his line from 10.65, the silence timeout at 10.99)."""
    from test_voice_smart import VAD
    from voice_conversation.speech import Limits, Segmenter

    def spoken(segmenter, start, voiced_until, closed):
        frames = round((voiced_until - start) / 0.02) + 1
        for index in range(frames):
            assert segmenter.feed(2, b"\x01" * 3840, start + index * 0.02)[0] is None
        utterance, = segmenter.expire(closed)
        return utterance

    async def check():
        s, playing, finish = _a_line_playing("Whatever you say then, fool.")
        s.stt = NS(transcribe=AsyncMock(side_effect=["Whatever you say then, fool.", "Whatever you say then, you fool.",
                                                     "Whatever you say then, fool."]))
        reply = asyncio.create_task(s.answer(1, "hello", s.generation, s.epochs[1]))
        await asyncio.wait_for(playing.wait(), 5)
        began = s.said_at["whatever you say then fool"][0]
        segmenter = Segmenter(Limits(), VAD)
        before = spoken(segmenter, began - 0.65, began - 0.27, began + 0.34)
        worker = asyncio.create_task(s.transcribe_loop())

        async def heard(count):
            for _ in range(250):
                if s.metrics["stt_success"] >= count:
                    return
                await asyncio.sleep(0.02)

        try:
            s.enqueue(before)                                     # exactly his words
            s.enqueue(spoken(segmenter, began - 0.65, began - 0.27, began + 0.34))   # ... and loosely
            await heard(2)
            assert s.metrics["stt_success"] == 2
            assert s.metrics["echo_dropped"] == 0
            s.enqueue(spoken(segmenter, began + 0.1, began + 0.5, began + 1.15))    # heard as he spoke: echo
            await heard(3)
            assert s.metrics["echo_dropped"] == 1
        finally:
            finish.set()
            worker.cancel()
            await asyncio.gather(worker, reply, return_exceptions=True)
        assert before.ended == began + 0.34                   # segmenting still goes by the silence timeout
        assert before.last_voiced == pytest.approx(began - 0.27)

    asyncio.run(check())


def test_the_loose_match_compares_only_with_lines_playing_while_they_spoke():
    """ASTRA (4868b64): "whatever you say then fool" played from 100 to 102 and "try again" from 103. The caller
    saying "whatever you say then you fool" from 103.1 to 104 was dropped as echo: the loose match still compared
    with lines that had stopped in the three seconds before they began."""
    async def check():
        s = make_session()
        s.remember_said("whatever you say then fool", 100.0, 102.0)
        s.remember_said("try again", 103.0, None)                     # playing now
        assert not s.echo_of_own_words("whatever you say then you fool", 103.1, 104.0)
        assert s.echo_of_own_words("whatever you say then fool", 103.1, 104.0)     # exactly: the 3 s tail stays
        s = make_session()
        s.remember_said("try again", 103.0, 104.0)
        s.remember_said("that is enough for today", 104.2, None)
        # echo running across two lines that both played while they spoke still counts
        assert s.echo_of_own_words("try again and that is enough for today", 103.5, 105.0)

    asyncio.run(check())


@pytest.mark.parametrize("text,join", [
    # ASTRA's review of 4868b64: a negative word in their reason is not taking the invitation back
    ("Scara, join VC because I have no one to talk to.", True),
    ("Scara, join VC and don't forget to say hello.", True),
    ("Scara, join vc so no one is lonely", True),
    ("Scara, join vc because I don't want to be alone", True),
    ("Scara, join vc and never leave", True),
    ("Scara, join vc and don't forget it this time", True),
    ("Scara, join vc and dont forget it this time", True),
    ("Scara, join vc and do not forget it this time", True),
    ("Scara, join VC and tell me why they don't", True),
    ("Scara, join VC and explain why cats do not", True),
    # taking it back still keeps him out
    ("Scara, join vc and no, I changed my mind", False),
    ("Scara, join vc and never mind, forget it", False),
    ("Scara, join vc and actually no", False),
    ("Scara, join vc and no", False),
    ("Scara, join vc so nah", False),
    ("Scara, join vc and don't, actually", False),
    ("Scara, join vc and forget it", False),
    ("Scara, join vc and just kidding", False),
    ("Scara, join vc and actually don't join", False),
    ("Scara, join vc and don't bother", False),
    ("Scara, join vc and scratch that", False),
    ("Scara, join vc and cancel that", False),
    ("Scara, join vc and never mind", False),
    ("Scara, join vc and nvm", False),
    ("Scara, join vc and jk", False),
    ("Scara, join vc because I'm bored, I'm kidding", False),
    ("Scara, join vc and forget about it", False),
    ("Scara, join vc and no, don't join", False),
    ("Scara, join vc and no, don't come", False),
    ("Scara, join vc and no, don't do that", False),
    ("Scara, join vc and wait, no", False),
    ("Scara, join vc and no thanks", False),
    # ASTRA's review of 83ae5c5: withdrawn invitations with pause punctuation or polite phrasing
    ("Scara, join VC and keep me company. Wait... no.", False),
    ("Scara, join VC and keep me company. Actually, please don't.", False),
    ("Scara, join VC and wait—no!", False),
    ("Scara, join VC and actually do not.", False),
    ("Scara, join VC and keep me company. Please don't.", False),
])
def test_only_taking_the_invitation_back_keeps_him_out(text, join):
    assert bool(join_intent(text, "scaramouche")) is join


# ── ASTRA's review of 83ae5c5 ────────────────────────────────────────────────
def test_a_retry_button_racing_the_automatic_rerun_deletes_nothing_said_after_the_wipe(runtime, monkeypatch, tmp_path):
    """ASTRA (83ae5c5) #1: the retry button pauses right after unfinished() returns True; meanwhile the automatic
    rerun finishes and the user saves a new message. Resuming must not create a second COMPLETE job or wipe it."""
    import sqlite3

    from privacy_deletion import PrivacyDeletionCoordinator

    async def check():
        memory = _memory(tmp_path)
        await memory.init()
        await memory.add_message(7, 44, "user", "my old secret")
        deletion = PrivacyDeletionCoordinator(memory.db_path, {
            "memory_local": memory.reset_user_local, "memory_shared": memory.reset_user_shared,
        })
        deletion.settle_seconds = 0.1
        monkeypatch.setattr(runtime, "PRIVACY_DELETION", deletion)
        saver, started, release = _held_write(deletion, 7)
        await started.wait()
        view = runtime.ResetView(7)
        first, pressing = _press(view)
        await pressing
        assert "again by itself" in first.edit_original_response.call_args.kwargs["content"]
        assert view.request_id

        real_unfinished = deletion.unfinished
        checked, resume, paused = asyncio.Event(), asyncio.Event(), []

        async def slow_unfinished(request_id):
            still = await real_unfinished(request_id)
            if still and not paused:
                paused.append(request_id)
                checked.set()
                await resume.wait()
            return still

        deletion.unfinished = slow_unfinished
        again, retrying = _press(view)
        retry_task = asyncio.create_task(retrying)
        await asyncio.wait_for(checked.wait(), 5)
        release.set()
        await saver
        await _until_finished(deletion, 7)
        assert not await deletion.is_pending(7)
        async with deletion.writes(7, deletion.write_epoch(7)) as may_write:
            assert may_write
            await memory.add_message(7, 44, "user", "saved after the wipe")
        resume.set()
        await asyncio.wait_for(retry_task, 5)
        assert _rows_about((memory.db_path,), 7)
        with sqlite3.connect(memory.db_path) as db:
            jobs = db.execute("SELECT status FROM privacy_deletion_jobs WHERE user_id=7").fetchall()
        assert jobs == [("COMPLETE",)]
        assert view.confirm.disabled
        assert "already" in again.edit_original_response.call_args.kwargs["content"].lower()

    asyncio.run(check())


def test_retry_on_a_finished_or_unknown_request_is_a_noop(tmp_path):
    """ASTRA (83ae5c5) #1: retry() on a finished or unknown request returns None, changes no epoch, creates no job."""
    import sqlite3

    from privacy_deletion import PrivacyDeletionCoordinator

    async def check():
        memory = _memory(tmp_path)
        await memory.init()
        deletion = PrivacyDeletionCoordinator(memory.db_path, {"memory_local": memory.reset_user_local})
        first = await deletion.run(7)
        assert first.complete
        epoch = deletion.write_epoch(7)
        assert await deletion.retry(7, first.request_id) is None
        assert deletion.write_epoch(7) == epoch
        assert await deletion.retry(7, "unknown-request-id") is None
        assert deletion.write_epoch(7) == epoch
        with sqlite3.connect(memory.db_path) as db:
            jobs = db.execute("SELECT status FROM privacy_deletion_jobs WHERE user_id=7").fetchall()
        assert jobs == [("COMPLETE",)]

    asyncio.run(check())


def test_deletions_for_the_same_person_wait_their_turn_while_another_person_does_not(tmp_path):
    """ASTRA (83ae5c5) #1: a second run() for the same person waits for the first; another person's run does not."""
    from privacy_deletion import PrivacyDeletionCoordinator

    async def check():
        memory = _memory(tmp_path)
        await memory.init()
        entered, go = asyncio.Event(), asyncio.Event()
        seen = []

        async def slow_for_seven(uid):
            seen.append(uid)
            if uid == 7 and seen.count(7) == 1:
                entered.set()
                await go.wait()

        deletion = PrivacyDeletionCoordinator(memory.db_path, {
            "memory_local": memory.reset_user_local, "slow": slow_for_seven,
        })
        first = asyncio.create_task(deletion.run(7))
        await asyncio.wait_for(entered.wait(), 5)
        second = asyncio.create_task(deletion.run(7))
        other = asyncio.create_task(deletion.run(8))
        assert (await asyncio.wait_for(other, 2)).complete
        await asyncio.sleep(0.1)
        assert not second.done()
        go.set()
        assert (await asyncio.wait_for(first, 5)).complete
        assert (await asyncio.wait_for(second, 5)).complete

    asyncio.run(check())


def test_a_pending_deletion_skips_the_arrival_greeting_and_saves_nothing_spoken(monkeypatch, tmp_path):
    """ASTRA (83ae5c5) #2: a pending RETRYABLE deletion must suppress the personalized arrival greeting and keep
    remember() from saving anything until the deletion finishes."""
    from privacy_deletion import PrivacyDeletionCoordinator
    from voice_conversation.integration import VoiceConversation

    async def check():
        service, ctx, _ = _started_voice(monkeypatch)
        service.queue_greeting = VoiceConversation.queue_greeting.__get__(service, VoiceConversation)
        memory = _memory(tmp_path)
        await memory.init()
        await memory.upsert_user(2, "pearl", "Pearl")
        await memory.add_message(2, 10, "user", "earlier line")
        failing = [True]

        async def tarot_final(uid):
            if failing[0]:
                raise RuntimeError("tarot store unavailable")

        deletion = PrivacyDeletionCoordinator(memory.db_path, {
            "memory_local": memory.reset_user_local,
            "memory_shared": memory.reset_user_shared,
            "tarot_final": tarot_final,
        })
        service.privacy = deletion
        monkeypatch.setattr("voice_conversation.integration.random.random", lambda: 0.75)
        try:
            await service.command(ctx, "start")
            service.mem = memory
            session = service.sessions[5]
            session.participants.add(2)
            session.playback = NS(play=AsyncMock(return_value=True), stop=AsyncMock(),
                                  vc=NS(is_playing=lambda: False), source=None)
            service.tts = AsyncMock(return_value=b"audio")

            first = await deletion.run(2)
            assert not first.complete and first.pending_stage == "tarot_final"
            assert await deletion.is_pending(2)
            paths = (memory.db_path, memory.shared_db_path)

            pearl = NS(id=2, guild=NS(id=5), display_name="Pearl")
            service.queue_greeting(session, pearl)
            if service.greeting_tasks:
                await asyncio.wait_for(asyncio.gather(*list(service.greeting_tasks.values())), 5)
            if session.response_task:
                await asyncio.wait_for(asyncio.gather(session.response_task, return_exceptions=True), 5)

            session.playback.play.assert_not_awaited()
            assert _rows_about(paths, 2) == {}

            await session.remember(2, "So Pearl returned.")
            assert _rows_about(paths, 2) == {}

            failing[0] = False
            assert (await deletion.run(2)).complete
            assert _rows_about(paths, 2) == {}

            await session.remember(2, "Hello again.")
            assert _rows_about(paths, 2).get("messages") == 1
        finally:
            await service.close()
            await service.bot.close()

    asyncio.run(check())


@pytest.mark.parametrize("case", ["during_context_load", "during_first_request", "on_rate_limit_rotation"])
def test_a_withdrawn_reply_never_reaches_the_ai_across_load_retries_or_key_rotation(runtime, monkeypatch, tmp_path, case):
    """ASTRA (83ae5c5) #3: carrying the privacy epoch through context loading, reply retries, and API-key rotation."""
    from privacy_deletion import PrivacyDeletionCoordinator

    async def check():
        memory = _memory(tmp_path)
        await memory.init()
        await memory.upsert_user(7, "seven", "Seven")
        failing = [True]

        async def later_stage(uid):
            if failing[0]:
                raise RuntimeError("store down")

        deletion = PrivacyDeletionCoordinator(memory.db_path, {
            "memory_local": memory.reset_user_local, "later": later_stage,
        })
        monkeypatch.setattr(runtime, "mem", memory)
        monkeypatch.setattr(runtime, "PRIVACY_DELETION", deletion)
        monkeypatch.setattr(runtime, "_learn_user_state", AsyncMock())
        monkeypatch.setattr(runtime, "_self_model_policy", lambda: NS(observe=AsyncMock()))
        monitor = NS(record_provider_success=Mock(), record_provider_failure=Mock())
        monkeypatch.setattr(runtime, "environment_monitor", monitor)

        calls = []

        def make_client(label):
            def create(**kwargs):
                calls.append(label)
                if case == "during_first_request" and len(calls) == 1:
                    deletion._epochs[7] += 1
                    return NS(choices=[NS(message=NS(content=""))])
                if case == "on_rate_limit_rotation" and label == "key1":
                    deletion._epochs[7] += 1
                    raise RuntimeError("429 rate_limit exceeded")
                return NS(choices=[NS(message=NS(content="Hmph. Whatever."))])

            return NS(chat=NS(completions=NS(create=create)))

        monkeypatch.setattr(runtime.ai, "_clients", [make_client("key1"), make_client("key2")])
        monkeypatch.setattr(runtime.ai, "_idx", 0)

        loading, release = asyncio.Event(), asyncio.Event()

        async def load_context(request, user, interaction):
            if case == "during_context_load":
                loading.set()
                await release.wait()
            return runtime._minimal_response_context(request, user, interaction)

        monkeypatch.setattr(runtime, "_load_response_context", load_context)
        user = await memory.get_user(7)
        task = asyncio.create_task(runtime.get_response(
            7, 44, "Scaramouche, my secret plan is to win.", user, "Seven", "<@7>", defer_delivery=True,
        ))
        if case == "during_context_load":
            await asyncio.wait_for(loading.wait(), 5)
            assert not (await deletion.run(7)).complete
            release.set()
        reply = await asyncio.wait_for(task, 5)
        assert reply
        if case == "during_context_load":
            assert calls == []
        elif case == "during_first_request":
            assert calls == ["key1"]
        else:
            assert calls == ["key1"]
        monitor.record_provider_failure.assert_not_called()

    asyncio.run(check())


def test_a_withdrawn_reply_never_calls_the_search_provider(runtime, monkeypatch):
    """ASTRA (83ae5c5) #3: _search_for refuses to call the search provider once the reply has been withdrawn."""
    from response_context import ResponseRequest

    async def check():
        search = AsyncMock(return_value=NS(sources=(), source_list="", factual_context="", confidence="NONE"))
        monkeypatch.setattr(runtime, "_grounded_search_bundle", search)
        current = [False]
        req = ResponseRequest(
            7, 20, "Look up the weather in Kyoto", "Seven", "<@7>",
            voice_call={"length": "short", "transcript": ""},
            privacy_current=lambda: current[0],
        )
        with pytest.raises(runtime.ReplyWithdrawn):
            await runtime._search_for(req)
        search.assert_not_awaited()
        current[0] = True
        await runtime._search_for(req)
        search.assert_awaited_once_with("the weather in Kyoto", still=req.privacy_current)

    asyncio.run(check())


def test_a_withdrawn_reply_never_searches_through_get_response(runtime, monkeypatch, tmp_path):
    """ASTRA (83ae5c5) #3: a deletion running while context loads before search stops the search provider call too."""
    from privacy_deletion import PrivacyDeletionCoordinator

    async def check():
        memory = _memory(tmp_path)
        await memory.init()
        await memory.upsert_user(7, "seven", "Seven")
        deletion = PrivacyDeletionCoordinator(memory.db_path, {"memory_local": memory.reset_user_local})
        monkeypatch.setattr(runtime, "mem", memory)
        monkeypatch.setattr(runtime, "PRIVACY_DELETION", deletion)
        monkeypatch.setattr(runtime, "_learn_user_state", AsyncMock())
        monkeypatch.setattr(runtime, "_self_model_policy", lambda: NS(observe=AsyncMock()))
        monkeypatch.setattr(runtime, "_retrieve_memory_context", AsyncMock(return_value=NS(fragments=[], selected=[])))
        monkeypatch.setattr(runtime, "_partner_prompt_context", AsyncMock(return_value=""))
        monkeypatch.setattr(runtime, "_duo_prompt_context", AsyncMock(return_value=""))
        monkeypatch.setattr(runtime, "_recent_reply_context", AsyncMock(return_value=([], runtime.PatternScopeSamples())))
        monkeypatch.setattr(runtime.self_store, "context", AsyncMock(return_value=NS(prompt_fragment=lambda: "", dimensions={})))
        search = AsyncMock(return_value=NS(sources=(), source_list="", factual_context="", confidence="NONE"))
        monkeypatch.setattr(runtime, "_grounded_search_bundle", search)
        provider = Mock(return_value=NS(choices=[NS(message=NS(content="Fine."))]))
        monkeypatch.setattr(runtime.ai, "call_with_retry", provider)

        paused, release = asyncio.Event(), asyncio.Event()

        async def slow_world(*args, **kwargs):
            paused.set()
            await release.wait()
            return {}, ""

        monkeypatch.setattr(runtime.WORLD, "response_context", slow_world)
        user = await memory.get_user(7)
        task = asyncio.create_task(runtime.get_response(
            7, 44, "Look up the weather in Kyoto", user, "Seven", "<@7>",
            voice_call={"length": "short", "transcript": ""}, defer_delivery=True,
        ))
        await asyncio.wait_for(paused.wait(), 5)
        assert (await deletion.run(7)).complete
        release.set()
        await asyncio.wait_for(task, 5)
        search.assert_not_awaited()
        provider.assert_not_called()

    asyncio.run(check())


@pytest.mark.parametrize("failure", ["fish_returns_none", "fish_raises", "mooded_raises"])
def test_no_google_or_second_fish_fallback_runs_after_deletion(runtime, monkeypatch, tmp_path, failure):
    """ASTRA (83ae5c5) #4: when a deletion runs while Fish is paused and Fish returns None, raises, or
    get_audio_mooded raises, neither gTTS nor a second Fish attempt may run."""
    import threading

    import voice_handler
    from privacy_deletion import PrivacyDeletionCoordinator

    async def check():
        service, ctx, _ = _started_voice(monkeypatch)
        memory = _memory(tmp_path)
        await memory.init()
        await memory.upsert_user(1, "test", "Test")
        deletion = PrivacyDeletionCoordinator(memory.db_path, {
            "memory_local": memory.reset_user_local, "memory_shared": memory.reset_user_shared,
        })
        service.privacy = deletion
        service.tts = runtime.get_audio_with_mood
        monkeypatch.setattr(runtime, "FISH_AUDIO_API_KEY", "test-fish-key")

        gtts = AsyncMock(return_value=b"gtts-audio")
        monkeypatch.setattr(voice_handler, "generate_tts_gtts", gtts)

        fish_calls = []
        entered_loop = asyncio.Event()
        release_thread = threading.Event()
        release_async = asyncio.Event()
        loop = asyncio.get_running_loop()

        def fake_fish(text, api_key, chunk_length=220, **kwargs):
            fish_calls.append(text)
            loop.call_soon_threadsafe(entered_loop.set)
            release_thread.wait(timeout=5)
            if failure == "fish_raises":
                raise RuntimeError("fish crashed")
            return None

        monkeypatch.setattr(voice_handler, "_fish_tts_blocking", fake_fish)

        if failure == "mooded_raises":
            async def failing_mooded(*args, **kwargs):
                entered_loop.set()
                await release_async.wait()
                raise RuntimeError("mooded crashed")

            monkeypatch.setattr(voice_handler, "get_audio_mooded", failing_mooded)
            fish_async = AsyncMock(return_value=b"second-fish")
            monkeypatch.setattr(voice_handler, "generate_tts_fish_audio", fish_async)
        else:
            fish_async = None

        try:
            await service.command(ctx, "start")
            service.mem = memory
            session = service.sessions[5]
            task = asyncio.create_task(session.synthesize(1, "So your secret plan is to win."))
            await asyncio.wait_for(entered_loop.wait(), 5)
            assert (await deletion.run(1)).complete
            release_thread.set()
            release_async.set()
            audio = await asyncio.wait_for(task, 5)
            assert audio is None
            gtts.assert_not_awaited()
            if failure == "mooded_raises":
                fish_async.assert_not_awaited()
                assert fish_calls == []
            else:
                assert len(fish_calls) == 1
        finally:
            release_thread.set()
            release_async.set()
            await service.close()
            await service.bot.close()

    asyncio.run(check())


def test_a_repeated_identical_line_keeps_its_earlier_echo_timing(monkeypatch):
    """ASTRA (83ae5c5) #8: repeating the same line must not overwrite the earlier playback's interval."""
    import discord

    clock, offset = _fake_clock(monkeypatch)

    async def check():
        s = make_session()
        s.remember_said("whatever you say then fool", 100.0, 102.0)
        s.remember_said("whatever you say then fool", 108.0, 110.0)
        # audio overlapping the first playback still counts as echo (exact and loose)
        assert s.echo_of_own_words("whatever you say then fool", 101.0, 102.5)
        assert s.echo_of_own_words("whatever you say then you fool", 101.0, 102.5)
        # the 3 s tail after the first playback holds for exact, not loose
        assert s.echo_of_own_words("whatever you say then fool", 103.5, 104.5)
        assert not s.echo_of_own_words("whatever you say then you fool", 103.5, 104.5)
        # audio overlapping neither playback is not echo
        assert not s.echo_of_own_words("whatever you say then fool", 106.0, 107.0)
        assert not s.echo_of_own_words("whatever you say then you fool", 106.0, 107.0)
        # audio overlapping the second playback counts as echo
        assert s.echo_of_own_words("whatever you say then fool", 109.0, 110.5)
        assert s.echo_of_own_words("whatever you say then you fool", 109.0, 110.5)

        # through real answer() playback: two plays succeed, a third is refused by Discord
        refuse = [False]

        async def play(audio):
            if refuse[0]:
                raise discord.ClientException("Not connected to voice.")
            offset[0] += 1.0
            return True

        s2 = make_session(
            playback=NS(play=play, stop=AsyncMock(), vc=NS(is_playing=lambda: False), source=None),
            respond=AsyncMock(return_value="Whatever you say then, fool."),
        )
        s2.active = True
        t1 = clock.monotonic()
        await s2.answer(1, "one", s2.generation, s2.epochs[1])
        offset[0] += 8.0
        t2 = clock.monotonic()
        await s2.answer(1, "two", s2.generation, s2.epochs[1])
        assert s2.echo_of_own_words("whatever you say then fool", t1 + 0.2, t1 + 0.8)
        assert not s2.echo_of_own_words("whatever you say then fool", t1 + 5.0, t1 + 6.0)
        assert s2.echo_of_own_words("whatever you say then fool", t2 + 0.2, t2 + 0.8)
        offset[0] += 8.0
        t3 = clock.monotonic()
        refuse[0] = True
        with contextlib.suppress(Exception):
            await s2.answer(1, "three", s2.generation, s2.epochs[1])
        assert not s2.echo_of_own_words("whatever you say then fool", t3 + 0.2, t3 + 0.8)
        assert s2.echo_of_own_words("whatever you say then fool", t1 + 0.2, t1 + 0.8)
        assert s2.echo_of_own_words("whatever you say then fool", t2 + 0.2, t2 + 0.8)

    asyncio.run(check())


# ── Follow-up audit around the 83ae5c5 fixes ─────────────────────────────────
def test_a_withdrawn_reply_starting_with_a_rare_phrase_writes_no_phrase_cooldown(runtime, monkeypatch, tmp_path):
    """Audit gap: _finalize_character_reply called _apply_phrase_policy even after deletion had moved the epoch on,
    inserting a scaramouche:user:<uid> row into phrase_cooldowns after a COMPLETE wipe."""
    from privacy_deletion import PrivacyDeletionCoordinator

    async def check():
        memory = _memory(tmp_path)
        await memory.init()
        await memory.upsert_user(7, "seven", "Seven")
        deletion = PrivacyDeletionCoordinator(memory.db_path, {
            "memory_local": memory.reset_user_local, "memory_shared": memory.reset_user_shared,
        })
        monkeypatch.setattr(runtime, "mem", memory)
        monkeypatch.setattr(runtime, "PRIVACY_DELETION", deletion)
        monkeypatch.setattr(runtime, "_learn_user_state", AsyncMock())
        monkeypatch.setattr(runtime, "_self_model_policy", lambda: NS(observe=AsyncMock()))
        monkeypatch.setattr(runtime, "_load_response_context", AsyncMock(
            side_effect=lambda req, u, inter: runtime._minimal_response_context(req, u, inter),
        ))
        thinking, release = asyncio.Event(), asyncio.Event()

        async def slow_model(context):
            thinking.set()
            await release.wait()
            return runtime.GeneratedResponse("Tch. Keep your plan.", context, False, "", 1, False)

        monkeypatch.setattr(runtime, "_generate_character_reply", slow_model)
        user = await memory.get_user(7)
        task = asyncio.create_task(runtime.get_response(
            7, 44, "hello", user, "Seven", "<@7>", defer_delivery=True,
        ))
        await asyncio.wait_for(thinking.wait(), 5)
        assert (await deletion.run(7)).complete
        release.set()
        assert await asyncio.wait_for(task, 5)
        assert _rows_about((memory.db_path, memory.shared_db_path), 7) == {}

    asyncio.run(check())


def test_speech_during_a_pending_deletion_does_not_enter_call_transcript_or_features(monkeypatch, tmp_path):
    """Audit gap: while a deletion is RETRYABLE, words spoken by that user still entered call_log and feature_router
    even after voice_call_transcript and voice_social were already marked COMPLETE."""
    from privacy_deletion import PrivacyDeletionCoordinator

    async def check():
        service, ctx, _ = _started_voice(monkeypatch)
        memory = _memory(tmp_path)
        await memory.init()
        failing = [True]

        async def tarot_final(uid):
            if failing[0]:
                raise RuntimeError("tarot store down")

        deletion = PrivacyDeletionCoordinator(memory.db_path, {
            "memory_local": memory.reset_user_local,
            "voice_call_transcript": service.forget_call_lines,
            "tarot_final": tarot_final,
        })
        service.privacy = deletion
        try:
            await service.command(ctx, "start")
            service.mem = memory
            session = service.sessions[5]
            session.participants.add(2)
            session.segmenter = NS(users={}, metrics={}, speaking=lambda: set())
            session.stt = NS(transcribe=AsyncMock(side_effect=lambda pcm, **kw: pcm.decode()))
            session.feature_router = NS(handle_event=AsyncMock(return_value={}), permit=AsyncMock(return_value=True),
                                        revoke=Mock())
            leave_spy = AsyncMock()
            session.on_spoken_leave = leave_spy

            first = await deletion.run(2)
            assert not first.complete and first.pending_stage == "tarot_final"
            worker = asyncio.create_task(session.transcribe_loop())
            _hear(session, 2, "My secret during pending wipe")
            await asyncio.sleep(0.3)
            assert "secret during pending wipe" not in session.call_transcript()
            session.feature_router.handle_event.assert_not_awaited()
            service.respond.assert_not_awaited()

            # spoken leave still works while their deletion is pending
            _hear(session, 2, "Scaramouche, leave voice channel")
            await asyncio.sleep(0.3)
            leave_spy.assert_awaited_once_with(2)

            await _stop(session, worker)
            session.leave_requested = False
            failing[0] = False
            assert (await deletion.run(2)).complete
            assert "secret during pending wipe" not in session.call_transcript()

            # after completion, speech enters the transcript again
            worker = asyncio.create_task(session.transcribe_loop())
            _hear(session, 2, "Back to normal now")
            await asyncio.sleep(0.3)
            await _stop(session, worker)
            assert "Back to normal now" in session.call_transcript()
        finally:
            await service.close()
            await service.bot.close()

    asyncio.run(check())


def test_post_response_effects_do_not_send_user_words_to_ai_after_deletion(runtime, monkeypatch):
    """Audit gap: _apply_post_response_effects checked privacy only before saving, still sending user words and name
    to Groq (qai) after their deletion had already started."""
    from interaction_policy import InteractionContext
    from privacy_deletion import PrivacyDeletionCoordinator

    async def check():
        deletion = PrivacyDeletionCoordinator(":memory:", {})
        monkeypatch.setattr(runtime, "PRIVACY_DELETION", deletion)
        monkeypatch.setattr(runtime.random, "random", lambda: 0.0)
        qai_spy = AsyncMock(return_value="YES")
        monkeypatch.setattr(runtime, "qai", qai_spy)
        interaction = InteractionContext(user_id=7, channel_id=44)
        interaction.privacy_epoch = deletion.write_epoch(7)
        deletion._epochs[7] += 1
        user = {"affection": 60, "mood": -9, "conflict_open": True, "conflict_summary": "broken promise"}
        prepared = NS(user_id=7, channel_id=44, user=user, content="my secret inside joke from before deletion")
        await runtime._apply_post_response_effects(NS(author=NS(display_name="Seven")), interaction, prepared)
        qai_spy.assert_not_awaited()

    asyncio.run(check())


def test_send_voice_and_normal_delivery_skip_tts_after_deletion(runtime, monkeypatch):
    """Audit gap: _deliver_normal_reply called send_voice -> get_audio_with_mood without the reply's privacy check,
    so Fish/gTTS still received the reply text after their deletion started."""
    import voice_handler
    from interaction_policy import classify
    from privacy_deletion import PrivacyDeletionCoordinator
    from test_message_pipeline import fake_message, prepared

    async def check():
        deletion = PrivacyDeletionCoordinator(":memory:", {})
        memory = NS(add_message=AsyncMock(), consume_phrase=AsyncMock(return_value=False))
        monkeypatch.setattr(runtime, "PRIVACY_DELETION", deletion)
        monkeypatch.setattr(runtime, "mem", memory)
        monkeypatch.setattr(runtime, "FISH_AUDIO_API_KEY", "test-fish-key")
        monkeypatch.setattr(runtime, "maybe_react", AsyncMock())
        monkeypatch.setattr(runtime.troll, "after_reply", AsyncMock())
        fish_spy = Mock(return_value=None)
        gtts_spy = AsyncMock(return_value=b"gtts-audio")
        monkeypatch.setattr(voice_handler, "_fish_tts_blocking", fish_spy)
        monkeypatch.setattr(voice_handler, "generate_tts_gtts", gtts_spy)

        message = fake_message(runtime, content="send me a voice message")
        message.reply.return_value = NS(id=103, content="reply", author=NS(id=999))
        item = prepared(content="send me a voice message")
        interaction = classify(item.content, user_id=7, channel_id=20, guild_id=30)
        interaction.privacy_epoch = deletion.write_epoch(7)
        deletion._epochs[7] += 1
        await runtime._deliver_normal_reply(message, interaction, item, "Your secret plan is bold.")
        fish_spy.assert_not_called()
        gtts_spy.assert_not_awaited()
        memory.add_message.assert_not_awaited()

    asyncio.run(check())


# ── ASTRA's review of e99c567 ────────────────────────────────────────────────
def test_deletion_pending_db_error_fails_closed_and_keeps_transcribe_loop_alive():
    """ASTRA (e99c567) #1: a single database error during deletion_pending must fail closed, record a bounded
    metric/decision without speech content, and keep the worker alive so a spoken leave still runs."""
    import sqlite3

    async def check():
        calls = [0]

        async def flaky_pending(uid):
            calls[0] += 1
            if calls[0] == 1:
                raise sqlite3.OperationalError("database is locked")
            return False

        leave_spy = AsyncMock()
        on_failed = AsyncMock()
        s = make_session(
            stt=NS(transcribe=AsyncMock(side_effect=lambda pcm, **kw: pcm.decode())),
            deletion_pending=flaky_pending,
            on_spoken_leave=leave_spy,
            on_failed=on_failed,
        )
        s.feature_router = NS(
            handle_event=AsyncMock(return_value={}),
            permit=AsyncMock(return_value=True),
            revoke=Mock(),
        )
        s.active = True
        worker = asyncio.create_task(s.transcribe_loop())
        try:
            _hear(s, 2, "My secret appointment is on Tuesday.")
            await asyncio.sleep(0.2)
            assert not worker.done(), "transcribe_loop died on a single database error"
            assert "appointment" not in s.call_transcript()
            s.feature_router.handle_event.assert_not_awaited()
            s.respond.assert_not_awaited()
            assert s.metrics["privacy_check_failed"] == 1
            assert all("appointment" not in str(ev) for ev in s.events)
            on_failed.assert_not_awaited()

            _hear(s, 2, "Scaramouche, leave voice channel")
            for _ in range(50):
                if leave_spy.await_count:
                    break
                await asyncio.sleep(0.02)
            assert not worker.done()
            assert s.jobs.qsize() == 0
            leave_spy.assert_awaited_once_with(2)
        finally:
            await _stop(s, worker)

    asyncio.run(check())


def test_consecutive_deletion_pending_failures_trigger_leave_after_failure_and_success_resets():
    """ASTRA (e99c567) #1: consecutive lookup failures hand off to leave_after_failure; a success resets the count."""
    import sqlite3

    async def check():
        outcomes = iter([
            sqlite3.OperationalError("database is locked"),
            sqlite3.OperationalError("database is locked"),
            False,  # resets the consecutive counter
            sqlite3.OperationalError("database is locked"),
            sqlite3.OperationalError("database is locked"),
            sqlite3.OperationalError("database is locked"),
        ])

        async def pending(uid):
            item = next(outcomes)
            if isinstance(item, BaseException):
                raise item
            return item

        on_failed = AsyncMock()
        s = make_session(
            stt=NS(transcribe=AsyncMock(side_effect=lambda pcm, **kw: pcm.decode())),
            deletion_pending=pending,
            on_failed=on_failed,
        )
        s.active = True
        worker = asyncio.create_task(s.transcribe_loop())
        try:
            async def say(word, expected_count):
                _hear(s, 2, word)
                for _ in range(80):
                    if s.metrics["stt_success"] >= expected_count and s.jobs.empty():
                        break
                    await asyncio.sleep(0.02)
                await asyncio.sleep(0.02)

            await say("one", 1)
            await say("two", 2)
            await say("three", 3)
            on_failed.assert_not_awaited()
            assert "three" in s.call_transcript()
            assert "one" not in s.call_transcript() and "two" not in s.call_transcript()

            await say("four", 4)
            await say("five", 5)
            await say("six", 6)
            for _ in range(80):
                if on_failed.await_count:
                    break
                await asyncio.sleep(0.02)
            on_failed.assert_awaited_once()
            assert s.leave_requested
        finally:
            await _stop(s, worker)

    asyncio.run(check())


@pytest.mark.parametrize("during_lookup", ["deleted", "left"])
def test_delayed_deletion_pending_lookup_drops_speech_after_deletion_or_leave(
    monkeypatch, tmp_path, during_lookup
):
    """ASTRA (e99c567) #2: if deletion completes (or the speaker leaves) while deletion_pending is paused after
    reading False, the utterance must not reach call_log or feature_router."""
    from privacy_deletion import PrivacyDeletionCoordinator

    async def check():
        service, ctx, _ = _started_voice(monkeypatch)
        memory = _memory(tmp_path)
        await memory.init()
        deletion = PrivacyDeletionCoordinator(memory.db_path, {
            "memory_local": memory.reset_user_local,
            "voice_call_transcript": service.forget_call_lines,
        })
        service.privacy = deletion
        try:
            await service.command(ctx, "start")
            service.mem = memory
            session = service.sessions[5]
            session.participants.add(2)
            session.segmenter = NS(users={}, metrics={}, speaking=lambda: set())
            session.stt = NS(transcribe=AsyncMock(side_effect=lambda pcm, **kw: pcm.decode()))
            session.feature_router = NS(
                handle_event=AsyncMock(return_value={}),
                permit=AsyncMock(return_value=True),
                revoke=Mock(),
            )
            session.name_of = lambda uid: "Pearl" if uid == 2 else "Test"

            real_pending = session.deletion_pending
            paused, resume = asyncio.Event(), asyncio.Event()

            async def delayed_pending(uid):
                result = await real_pending(uid)
                assert result is False
                paused.set()
                await resume.wait()
                return result

            session.deletion_pending = delayed_pending
            worker = asyncio.create_task(session.transcribe_loop())
            try:
                _hear(session, 2, "I have an appointment on Tuesday.")
                await asyncio.wait_for(paused.wait(), 5)
                if during_lookup == "deleted":
                    assert (await deletion.run(2)).complete
                else:
                    session.consent(2, False)
                resume.set()
                await asyncio.sleep(0.25)
                assert "appointment" not in session.call_transcript()
                session.feature_router.handle_event.assert_not_awaited()
                service.respond.assert_not_awaited()
            finally:
                resume.set()
                await _stop(session, worker)
        finally:
            await service.close()
            await service.bot.close()

    asyncio.run(check())


@pytest.mark.parametrize("cancel_stage", [True, False])
def test_queued_arrival_greeting_is_dropped_after_completed_wipe(monkeypatch, tmp_path, cancel_stage):
    """ASTRA (e99c567) #3: a greeting queued while busy must not synthesize, play, or write memory after a
    completed wipe (both via forget_call_lines cancellation and via the write-epoch check)."""
    from privacy_deletion import PrivacyDeletionCoordinator
    from voice_conversation.integration import VoiceConversation

    async def check():
        service, ctx, _ = _started_voice(monkeypatch)
        service.queue_greeting = VoiceConversation.queue_greeting.__get__(service, VoiceConversation)
        memory = _memory(tmp_path)
        await memory.init()
        await memory.upsert_user(2, "pearl", "Pearl")
        await memory.add_message(2, 10, "user", "earlier line")
        stages = {
            "memory_local": memory.reset_user_local,
            "memory_shared": memory.reset_user_shared,
        }
        if cancel_stage:
            stages["voice_call_transcript"] = service.forget_call_lines
        deletion = PrivacyDeletionCoordinator(memory.db_path, stages)
        service.privacy = deletion
        monkeypatch.setattr("voice_conversation.integration.random.random", lambda: 0.75)
        try:
            await service.command(ctx, "start")
            service.mem = memory
            session = service.sessions[5]
            session.participants.add(2)
            session.playback = NS(
                play=AsyncMock(return_value=True), stop=AsyncMock(),
                vc=NS(is_playing=lambda: False), source=None,
            )
            service.tts = AsyncMock(return_value=b"audio")

            busy_release = asyncio.Event()
            session.response_task = asyncio.create_task(busy_release.wait())
            pearl = NS(id=2, guild=NS(id=5), display_name="Pearl")
            service.queue_greeting(session, pearl)
            assert (5, 2) in service.greeting_tasks

            assert (await deletion.run(2)).complete
            paths = (memory.db_path, memory.shared_db_path)
            assert _rows_about(paths, 2) == {}
            if cancel_stage:
                assert (5, 2) not in service.greeting_tasks

            busy_release.set()
            await asyncio.gather(session.response_task, return_exceptions=True)
            if service.greeting_tasks:
                await asyncio.wait_for(asyncio.gather(*list(service.greeting_tasks.values())), 5)
            if session.response_task and not session.response_task.done():
                await asyncio.wait_for(asyncio.gather(session.response_task, return_exceptions=True), 5)

            service.tts.assert_not_awaited()
            session.playback.play.assert_not_awaited()
            assert _rows_about(paths, 2) == {}
        finally:
            await service.close()
            await service.bot.close()

    asyncio.run(check())


def test_queued_partner_arrival_greeting_is_dropped_after_participant_wipe(monkeypatch, tmp_path):
    """ASTRA (e99c567) #3: a queued partner-arrival greeting submitting under a participant's uid must also drop
    when that participant's wipe completes before submission."""
    from privacy_deletion import PrivacyDeletionCoordinator

    async def check():
        service, ctx, _ = _started_voice(monkeypatch)
        memory = _memory(tmp_path)
        await memory.init()
        await memory.upsert_user(1, "test", "Test")
        deletion = PrivacyDeletionCoordinator(memory.db_path, {
            "memory_local": memory.reset_user_local,
            "memory_shared": memory.reset_user_shared,
            "voice_call_transcript": service.forget_call_lines,
        })
        service.privacy = deletion
        try:
            await service.command(ctx, "start")
            service.mem = memory
            session = service.sessions[5]
            session.playback = NS(
                play=AsyncMock(return_value=True), stop=AsyncMock(),
                vc=NS(is_playing=lambda: False), source=None,
            )
            service.tts = AsyncMock(return_value=b"audio")

            busy_release = asyncio.Event()
            session.response_task = asyncio.create_task(busy_release.wait())
            partner = NS(id=99, bot=True, guild=NS(id=5), voice=NS(channel=NS(id=session.channel_id)))
            service.queue_partner_arrival(session, partner)
            assert (5, 99) in service.greeting_tasks

            assert (await deletion.run(1)).complete
            paths = (memory.db_path, memory.shared_db_path)
            assert _rows_about(paths, 1) == {}

            busy_release.set()
            await asyncio.gather(session.response_task, return_exceptions=True)
            if service.greeting_tasks:
                await asyncio.wait_for(asyncio.gather(*list(service.greeting_tasks.values())), 5)
            if session.response_task and not session.response_task.done():
                await asyncio.wait_for(asyncio.gather(session.response_task, return_exceptions=True), 5)

            service.tts.assert_not_awaited()
            session.playback.play.assert_not_awaited()
            assert _rows_about(paths, 1) == {}
        finally:
            await service.close()
            await service.bot.close()

    asyncio.run(check())


def test_paused_voice_feature_social_memory_never_recreates_deleted_row(monkeypatch, tmp_path):
    """ASTRA (e99c567) #4 (repro 1): pausing the third deliberate interruption's store.remember while deletion
    runs must never recreate vc_social rows afterwards."""
    from privacy_deletion import PrivacyDeletionCoordinator
    from voice_conversation.features import AdvancedVC
    from voice_conversation.social_store import PREFERENCES

    async def check():
        service, ctx, _ = _started_voice(monkeypatch)
        memory = _memory(tmp_path)
        await memory.init()
        await memory.upsert_user(2, "pearl", "Pearl")
        service.mem = memory
        cfg = {
            "guilds": {
                "5": {
                    "enabled": True,
                    "allowed_voice_channels": [10],
                    "allowed_game_channels": [20],
                    "features": {
                        k: True for k in ("mockingbird", "duo", "interrogate", "escape", "soundboard", "awareness")
                    },
                }
            }
        }
        features = AdvancedVC(service, cfg)
        await features.store.init()
        service.features = features
        for key in PREFERENCES:
            await features.store.preference(2, key, True)
        deletion = PrivacyDeletionCoordinator(memory.db_path, {
            "memory_local": memory.reset_user_local,
            "memory_shared": memory.reset_user_shared,
            "voice_social": features.forget_user,
            "voice_call_transcript": service.forget_call_lines,
            "memory_local_final": memory.reset_user_local,
            "memory_shared_final": memory.reset_user_shared,
        })
        deletion.settle_seconds = 0.05
        service.privacy = deletion
        try:
            await service.command(ctx, "start")
            session = service.sessions[5]
            session.participants.add(2)
            router = session.feature_router
            assert router is not None

            # Two deliberate interruptions first.
            for _ in range(2):
                await session.feature_event("bot_interrupted", 2)
                await session.feature_event("utterance_completed", 2, "stop talking I am interrupting")
            assert await features.store.recall(2, 5) == []

            # Pause the third deliberate interruption right at store.remember.
            real_remember = features.store.remember
            paused, release = asyncio.Event(), asyncio.Event()

            async def slow_remember(uid, gid, kind, *args, **kwargs):
                if kind == "repeated_interruptions":
                    paused.set()
                    await release.wait()
                return await real_remember(uid, gid, kind, *args, **kwargs)

            features.store.remember = slow_remember
            await session.feature_event("bot_interrupted", 2)
            third = asyncio.create_task(
                session.feature_event("utterance_completed", 2, "stop talking I am interrupting again")
            )
            await asyncio.wait_for(paused.wait(), 5)
            await deletion.run(2)
            assert await features.store.recall(2, 5) == []
            release.set()
            await asyncio.wait_for(third, 5)
            await _until_finished(deletion, 2)
            assert not await deletion.is_pending(2)
            assert await features.store.recall(2, 5) == []
        finally:
            await service.close()
            await service.bot.close()

    asyncio.run(check())


def test_paused_voice_feature_never_restores_mockingbird_cache_after_deletion(monkeypatch, tmp_path):
    """ASTRA (e99c567) #4 (repro 2): pausing during utterance feature handling before Mockingbird updates
    router.last[uid] must not restore deleted speech into router.last after deletion."""
    from privacy_deletion import PrivacyDeletionCoordinator
    from voice_conversation.features import AdvancedVC
    from voice_conversation.social_store import PREFERENCES

    async def check():
        service, ctx, _ = _started_voice(monkeypatch)
        memory = _memory(tmp_path)
        await memory.init()
        await memory.upsert_user(2, "pearl", "Pearl")
        service.mem = memory
        cfg = {
            "guilds": {
                "5": {
                    "enabled": True,
                    "allowed_voice_channels": [10],
                    "allowed_game_channels": [20],
                    "features": {
                        k: True for k in ("mockingbird", "duo", "interrogate", "escape", "soundboard", "awareness")
                    },
                }
            }
        }
        features = AdvancedVC(service, cfg)
        await features.store.init()
        service.features = features
        for key in PREFERENCES:
            await features.store.preference(2, key, True)
        deletion = PrivacyDeletionCoordinator(memory.db_path, {
            "memory_local": memory.reset_user_local,
            "memory_shared": memory.reset_user_shared,
            "voice_social": features.forget_user,
            "voice_call_transcript": service.forget_call_lines,
            "memory_local_final": memory.reset_user_local,
            "memory_shared_final": memory.reset_user_shared,
        })
        deletion.settle_seconds = 0.05
        service.privacy = deletion
        try:
            await service.command(ctx, "start")
            session = service.sessions[5]
            session.participants.add(2)
            router = session.feature_router
            router.mock_mode = "MANUAL"

            real_recall = features.store.recall
            paused, release = asyncio.Event(), asyncio.Event()

            async def slow_recall(uid, gid):
                paused.set()
                await release.wait()
                return await real_recall(uid, gid)

            features.store.recall = slow_recall
            task = asyncio.create_task(
                session.feature_event("utterance_completed", 2, "Guys, maybe we should fight the boss first.")
            )
            await asyncio.wait_for(paused.wait(), 5)
            await deletion.run(2)
            assert 2 not in router.last
            release.set()
            await asyncio.wait_for(task, 5)
            await _until_finished(deletion, 2)
            assert not await deletion.is_pending(2)
            assert 2 not in router.last
            assert await features.store.recall(2, 5) == []
        finally:
            await service.close()
            await service.bot.close()

    asyncio.run(check())


def test_qai_and_maybe_react_never_call_provider_after_deletion_during_recent_samples(runtime, monkeypatch, tmp_path):
    """ASTRA (e99c567) #5: pausing _recent_reply_samples inside qai while a real deletion starts must stop both
    inside-joke classification and emoji selection from sending deleted content to the AI provider."""
    from interaction_policy import InteractionContext
    from privacy_deletion import PrivacyDeletionCoordinator

    async def check():
        memory = _memory(tmp_path)
        await memory.init()
        await memory.upsert_user(7, "seven", "Seven")
        await memory.add_message(7, 44, "user", "my appointment is at noon on Tuesday")
        deletion = PrivacyDeletionCoordinator(memory.db_path, {
            "memory_local": memory.reset_user_local,
            "memory_shared": memory.reset_user_shared,
        })
        monkeypatch.setattr(runtime, "mem", memory)
        monkeypatch.setattr(runtime, "PRIVACY_DELETION", deletion)
        monkeypatch.setattr(runtime.random, "random", lambda: 0.0)
        provider_prompts = []

        def fake_create(**kwargs):
            provider_prompts.append(kwargs["messages"])
            return NS(choices=[NS(message=NS(content="YES"))])

        monkeypatch.setattr(runtime.ai, "_clients", [NS(chat=NS(completions=NS(create=fake_create)))])
        monkeypatch.setattr(runtime.ai, "_idx", 0)
        remember_spy = Mock()
        monkeypatch.setattr(runtime, "remember_output", remember_spy)

        paused, resume = asyncio.Event(), asyncio.Event()

        async def slow_samples():
            paused.set()
            await resume.wait()
            return []

        monkeypatch.setattr(runtime, "_recent_reply_samples", slow_samples)
        interaction = InteractionContext(user_id=7, channel_id=44)
        interaction.privacy_epoch = deletion.write_epoch(7)
        secret = "my appointment is at noon on Tuesday, never repeat it"
        message = NS(
            id=123,
            author=NS(id=7, display_name="Seven"),
            channel=NS(id=44),
            guild=NS(id=30),
            content=secret,
            add_reaction=AsyncMock(),
        )
        prepared = NS(
            user_id=7, channel_id=44,
            user={"affection": 10, "mood": 0, "conflict_open": False},
            content=secret,
        )

        # 1) Inside-joke classification paused inside qai._recent_reply_samples.
        joke_task = asyncio.create_task(runtime._apply_post_response_effects(message, interaction, prepared))
        await asyncio.wait_for(paused.wait(), 5)
        assert (await deletion.run(7)).complete
        resume.set()
        await asyncio.wait_for(joke_task, 5)

        # 2) Emoji selection (maybe_react) with the same withdrawn interaction / paused inside qai.
        paused.clear()
        resume.clear()
        interaction2 = InteractionContext(user_id=7, channel_id=44)
        interaction2.privacy_epoch = deletion.write_epoch(7)
        react_task = asyncio.create_task(runtime.maybe_react(message, romance=True, interaction=interaction2))
        await asyncio.wait_for(paused.wait(), 5)
        assert (await deletion.run(7)).complete
        resume.set()
        await asyncio.wait_for(react_task, 5)

        assert provider_prompts == []
        remember_spy.assert_not_called()
        message.add_reaction.assert_not_awaited()

    asyncio.run(check())


def test_search_fallback_never_calls_second_provider_after_deletion(runtime, monkeypatch):
    """ASTRA (e99c567) #6: pausing the first search provider while deletion starts must prevent the fallback
    provider from receiving the withdrawn query."""
    import grounded_search
    from response_context import ResponseRequest

    async def check():
        grounded_search.clear_search_caches()
        paused, release = asyncio.Event(), asyncio.Event()
        first_queries, second_queries = [], []

        class FirstProvider:
            name = "first"

            async def search(self, query, limit, *, still=None):
                first_queries.append(query)
                paused.set()
                await release.wait()
                return []

        class SecondProvider:
            name = "second"

            async def search(self, query, limit, *, still=None):
                second_queries.append(query)
                return [grounded_search.SearchResult(
                    "Kyoto Pharmacy", "https://example.com/kyoto", "example.com", "Open late", provider="second",
                )]

        providers = [FirstProvider(), SecondProvider()]
        monkeypatch.setattr(grounded_search, "build_search_providers", lambda cfg=None: providers)

        current = [True]
        req = ResponseRequest(
            7, 20, "Look up pharmacies in Kyoto", "Seven", "<@7>",
            voice_call={"length": "short", "transcript": ""},
            privacy_current=lambda: current[0],
        )
        task = asyncio.create_task(runtime._search_for(req))
        await asyncio.wait_for(paused.wait(), 5)
        current[0] = False
        release.set()
        with pytest.raises(runtime.ReplyWithdrawn):
            await asyncio.wait_for(task, 5)
        assert first_queries == ["pharmacies in Kyoto"]
        assert second_queries == []

    asyncio.run(check())


@pytest.mark.parametrize("path", ["gtts", "fish"])
def test_tts_queued_behind_busy_executor_worker_never_calls_provider_after_deletion(monkeypatch, path):
    """ASTRA (e99c567) #7: speech generation queued behind an occupied executor worker must check still()
    inside the worker immediately before calling the speech provider."""
    import concurrent.futures
    import sys
    import threading
    import types

    import voice_handler

    async def check():
        loop = asyncio.get_running_loop()
        executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        old_executor = getattr(loop, "_default_executor", None)
        loop.set_default_executor(executor)
        worker_busy = asyncio.Event()
        release_worker = threading.Event()
        gtts_calls = []
        fish_calls = []

        class FakeGTTS:
            def __init__(self, text, **kwargs):
                gtts_calls.append(text)

            def write_to_fp(self, buf):
                buf.write(b"gtts-mp3")

        class FakeClient:
            def post(self, url, content=None, headers=None):
                fish_calls.append(content)
                return NS(status_code=200, content=b"fish-mp3")

            def close(self):
                pass

        monkeypatch.setitem(sys.modules, "gtts", types.SimpleNamespace(gTTS=FakeGTTS))
        monkeypatch.setattr(voice_handler.httpx, "Client", lambda **kwargs: FakeClient())
        monkeypatch.setattr(voice_handler._local, "client", None, raising=False)

        def block_worker():
            loop.call_soon_threadsafe(worker_busy.set)
            release_worker.wait(timeout=5)

        try:
            blocker = loop.run_in_executor(None, block_worker)
            await asyncio.wait_for(worker_busy.wait(), 5)

            current = [True]
            still = lambda: current[0]
            if path == "gtts":
                tts_task = asyncio.create_task(
                    voice_handler.get_audio_mooded("Your appointment is on Tuesday.", "", still=still)
                )
            else:
                tts_task = asyncio.create_task(
                    voice_handler.get_audio_mooded("Your appointment is on Tuesday.", "test-key", still=still)
                )
            await asyncio.sleep(0.05)  # queued behind the occupied worker while still() is True
            current[0] = False         # deletion completes before the worker becomes free
            release_worker.set()
            await asyncio.wait_for(blocker, 5)
            audio = await asyncio.wait_for(tts_task, 5)
            assert audio is None
            assert gtts_calls == []
            assert fish_calls == []
        finally:
            release_worker.set()
            loop._default_executor = old_executor
            executor.shutdown(wait=True)

    asyncio.run(check())


def test_stale_voice_note_after_synthesis_never_uploads_to_discord(runtime, monkeypatch):
    """ASTRA (e99c567) #8 (repro 1): if deletion completes while audio synthesis is running and succeeds,
    send_voice must re-check still() before channel.send so nothing reaches Discord or memory."""
    from interaction_policy import classify
    from privacy_deletion import PrivacyDeletionCoordinator
    from test_message_pipeline import fake_message, prepared

    async def check():
        deletion = PrivacyDeletionCoordinator(":memory:", {})
        memory = NS(add_message=AsyncMock(), consume_phrase=AsyncMock(return_value=False))
        monkeypatch.setattr(runtime, "PRIVACY_DELETION", deletion)
        monkeypatch.setattr(runtime, "mem", memory)
        monkeypatch.setattr(runtime, "FISH_AUDIO_API_KEY", "test-fish-key")
        monkeypatch.setattr(runtime, "maybe_react", AsyncMock())
        monkeypatch.setattr(runtime.troll, "after_reply", AsyncMock())

        synthesizing, finish = asyncio.Event(), asyncio.Event()

        async def slow_audio(*args, **kwargs):
            synthesizing.set()
            await finish.wait()
            return b"generated-mp3-bytes"

        monkeypatch.setattr(runtime, "get_audio_with_mood", slow_audio)
        message = fake_message(runtime, content="send me a voice message")
        item = prepared(content="send me a voice message")
        interaction = classify(item.content, user_id=7, channel_id=20, guild_id=30)
        interaction.privacy_epoch = deletion.write_epoch(7)

        deliver = asyncio.create_task(
            runtime._deliver_normal_reply(message, interaction, item, "Your appointment is on Tuesday.")
        )
        await asyncio.wait_for(synthesizing.wait(), 5)
        deletion._epochs[7] += 1
        finish.set()
        await asyncio.wait_for(deliver, 5)

        message.channel.send.assert_not_awaited()
        message.reply.assert_not_awaited()
        memory.add_message.assert_not_awaited()

    asyncio.run(check())


def test_withdrawn_voice_note_never_falls_back_to_text_while_ordinary_failure_still_does(runtime, monkeypatch):
    """ASTRA (e99c567) #8 (repro 2): a withdrawn voice note must never fall back to sending text, whereas an
    ordinary speech failure keeps the text fallback."""
    from interaction_policy import classify
    from privacy_deletion import PrivacyDeletionCoordinator
    from test_message_pipeline import fake_message, prepared

    async def check():
        deletion = PrivacyDeletionCoordinator(":memory:", {})
        memory = NS(add_message=AsyncMock(), consume_phrase=AsyncMock(return_value=False))
        monkeypatch.setattr(runtime, "PRIVACY_DELETION", deletion)
        monkeypatch.setattr(runtime, "mem", memory)
        monkeypatch.setattr(runtime, "FISH_AUDIO_API_KEY", "test-fish-key")
        monkeypatch.setattr(runtime, "maybe_react", AsyncMock())
        monkeypatch.setattr(runtime.troll, "after_reply", AsyncMock())
        monkeypatch.setattr(runtime, "get_audio_with_mood", AsyncMock(return_value=None))

        # Withdrawn before delivery -> no audio, no text fallback, no saved message.
        message = fake_message(runtime, content="send me a voice message")
        message.reply.return_value = NS(id=103, content="reply", author=NS(id=999))
        item = prepared(content="send me a voice message")
        interaction = classify(item.content, user_id=7, channel_id=20, guild_id=30)
        interaction.privacy_epoch = deletion.write_epoch(7)
        deletion._epochs[7] += 1
        await runtime._deliver_normal_reply(message, interaction, item, "Your appointment is on Tuesday.")
        message.channel.send.assert_not_awaited()
        message.reply.assert_not_awaited()
        memory.add_message.assert_not_awaited()

        # Ordinary speech failure (not deleted) -> still falls back to text.
        message2 = fake_message(runtime, content="send me a voice message")
        message2.reply.return_value = NS(id=104, content="reply", author=NS(id=999))
        interaction2 = classify(item.content, user_id=7, channel_id=20, guild_id=30)
        interaction2.privacy_epoch = deletion.write_epoch(7)
        assert await runtime._deliver_normal_reply(message2, interaction2, item, "Ordinary fallback reply.")
        message2.reply.assert_awaited_once()
        memory.add_message.assert_awaited_once()

    asyncio.run(check())


def test_voice_command_withdrawn_during_generation_sends_nothing_and_saves_nothing(runtime, monkeypatch, tmp_path):
    """ASTRA (e99c567) #8 (repro 3): deletion starting while !voice generates its reply must prevent speech
    synthesis, Discord upload, text fallback, and memory writes."""
    import voice_handler
    from privacy_deletion import PrivacyDeletionCoordinator

    async def check():
        memory = _memory(tmp_path)
        await memory.init()
        await memory.upsert_user(7, "seven", "Seven")
        deletion = PrivacyDeletionCoordinator(memory.db_path, {
            "memory_local": memory.reset_user_local,
            "memory_shared": memory.reset_user_shared,
        })
        monkeypatch.setattr(runtime, "mem", memory)
        monkeypatch.setattr(runtime, "PRIVACY_DELETION", deletion)
        monkeypatch.setattr(runtime, "FISH_AUDIO_API_KEY", "test-fish-key")
        monkeypatch.setattr(runtime.VOICE_CONVERSATION, "command", AsyncMock(return_value=False))
        monkeypatch.setattr(runtime, "_learn_user_state", AsyncMock())
        monkeypatch.setattr(runtime, "_self_model_policy", lambda: NS(observe=AsyncMock()))
        fish_spy = Mock(return_value=b"fish-mp3")
        gtts_spy = AsyncMock(return_value=b"gtts-mp3")
        monkeypatch.setattr(voice_handler, "_fish_tts_blocking", fish_spy)
        monkeypatch.setattr(voice_handler, "generate_tts_gtts", gtts_spy)

        generating, resume = asyncio.Event(), asyncio.Event()

        async def slow_load(request, user, interaction):
            generating.set()
            await resume.wait()
            return runtime._minimal_response_context(request, user, interaction)

        monkeypatch.setattr(runtime, "_load_response_context", slow_load)
        safe_reply_spy = AsyncMock()
        monkeypatch.setattr(runtime, "safe_reply", safe_reply_spy)

        class DummyTyping:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        ctx = NS(
            author=NS(id=7, display_name="Seven", mention="<@7>", __str__=lambda self: "seven"),
            channel=NS(id=44, send=AsyncMock()),
            guild=None,
            typing=lambda: DummyTyping(),
            reply=AsyncMock(),
        )
        cmd_task = asyncio.create_task(runtime.voice_cmd.callback(ctx, msg="My appointment is on Tuesday."))
        await asyncio.wait_for(generating.wait(), 5)
        assert (await deletion.run(7)).complete
        resume.set()
        await asyncio.wait_for(cmd_task, 5)

        fish_spy.assert_not_called()
        gtts_spy.assert_not_awaited()
        ctx.channel.send.assert_not_awaited()
        safe_reply_spy.assert_not_awaited()
        ctx.reply.assert_not_awaited()
        assert _rows_about((memory.db_path, memory.shared_db_path), 7) == {}

    asyncio.run(check())


# ── Follow-up audit around the e99c567 fixes ─────────────────────────────────
def test_food_comment_paused_during_cooldown_check_never_calls_provider_after_deletion(
    runtime, monkeypatch, tmp_path
):
    """Audit gap: _maybe_food_comment awaited phrase_cooldown_remaining and then sent the user's message to
    _qai_blocking without a privacy check, posting to Discord and remembering output after deletion."""
    from interaction_policy import classify
    from privacy_deletion import PrivacyDeletionCoordinator
    from test_message_pipeline import fake_message, prepared

    async def check():
        memory = _memory(tmp_path)
        await memory.init()
        await memory.upsert_user(7, "seven", "Seven")
        deletion = PrivacyDeletionCoordinator(memory.db_path, {
            "memory_local": memory.reset_user_local,
            "memory_shared": memory.reset_user_shared,
        })
        monkeypatch.setattr(runtime, "mem", memory)
        monkeypatch.setattr(runtime, "PRIVACY_DELETION", deletion)
        monkeypatch.setattr(runtime.random, "random", lambda: 0.0)
        provider_calls = []

        def fake_create(**kwargs):
            provider_calls.append(kwargs["messages"])
            return NS(choices=[NS(message=NS(content="COMMENT: Enjoy your lunch."))])

        monkeypatch.setattr(runtime.ai, "_clients", [NS(chat=NS(completions=NS(create=fake_create)))])
        monkeypatch.setattr(runtime.ai, "_idx", 0)
        remember_spy = Mock()
        monkeypatch.setattr(runtime, "remember_output", remember_spy)

        paused, release = asyncio.Event(), asyncio.Event()
        real_remaining = memory.phrase_cooldown_remaining

        async def slow_remaining(*args, **kwargs):
            paused.set()
            await release.wait()
            return await real_remaining(*args, **kwargs)

        memory.phrase_cooldown_remaining = slow_remaining
        message = fake_message(runtime, content="eating ramen before my private Tuesday appointment")
        item = prepared(content=message.content)
        interaction = classify(item.content, user_id=7, channel_id=20, guild_id=30)
        interaction.privacy_epoch = deletion.write_epoch(7)

        task = asyncio.create_task(runtime._maybe_food_comment(message, interaction, item))
        await asyncio.wait_for(paused.wait(), 5)
        assert (await deletion.run(7)).complete
        release.set()
        assert await asyncio.wait_for(task, 5) is False
        assert provider_calls == []
        message.channel.send.assert_not_awaited()
        remember_spy.assert_not_called()

    asyncio.run(check())


def test_playback_rechecks_privacy_after_feature_permit_await(tmp_path):
    """Audit gap: Session.answer checked live() before awaiting feature_router.permit() and then played the
    synthesized audio without re-checking live() afterwards."""
    from privacy_deletion import PrivacyDeletionCoordinator

    async def check():
        deletion = PrivacyDeletionCoordinator(str(tmp_path / "p.db"), {})
        paused, release = asyncio.Event(), asyncio.Event()
        permit_calls = [0]

        async def slow_permit(uid, kind):
            permit_calls[0] += 1
            if permit_calls[0] == 2:
                paused.set()
                await release.wait()
            return True

        playback = NS(play=AsyncMock(return_value=True), stop=AsyncMock(), vc=NS(is_playing=lambda: False), source=None)
        s = make_session(
            playback=playback,
            synthesize=AsyncMock(return_value=b"audio"),
            privacy_epoch=deletion.write_epoch,
        )
        s.feature_router = NS(permit=slow_permit, handle_event=AsyncMock(return_value={}), revoke=Mock())
        s.active = True
        epoch = deletion.write_epoch(1)
        task = asyncio.create_task(
            s.answer(1, "", s.generation, s.epochs[1], reply_override="First line. Second line.", feature_kind="mockingbird", privacy=epoch)
        )
        await asyncio.wait_for(paused.wait(), 5)
        deletion._epochs[1] += 1
        release.set()
        await asyncio.wait_for(task, 5)
        playback.play.assert_not_awaited()
        assert s.synthesize.await_count == 1

    asyncio.run(check())


# ── ASTRA's round-3 review of 2687a99 ────────────────────────────────────────
def test_deleted_speaker_lines_never_reach_ai_through_another_persons_reply(runtime, monkeypatch, tmp_path):
    """ASTRA (2687a99) #1: Pearl's deleted lines must never reach the AI through Kit's pending or in-flight reply,
    while an unchanged call transcript still reaches the reply generator as before."""
    from privacy_deletion import PrivacyDeletionCoordinator

    async def check():
        memory = _memory(tmp_path)
        await memory.init()
        await memory.upsert_user(1, "kit", "Kit")
        await memory.upsert_user(2, "pearl", "Pearl")
        service, ctx, _ = _started_voice(monkeypatch)
        service.mem = memory
        deletion = PrivacyDeletionCoordinator(memory.db_path, {
            "memory_local": memory.reset_user_local,
            "memory_shared": memory.reset_user_shared,
            "voice_call_transcript": service.forget_call_lines,
        })
        deletion.settle_seconds = 0.05
        service.privacy = deletion
        seen_contexts = []

        async def fake_respond(uid, text, context, **kw):
            # everything the reply generator is given: the context and, as its own argument, the call transcript
            seen_contexts.append((uid, text, context + "\n" + (kw.get("transcript") or "")))
            return "Fine."

        try:
            await service.command(ctx, "start")
            session = service.sessions[5]
            session.participants.update({1, 2})
            session.name_of = lambda uid: {1: "Kit", 2: "Pearl"}.get(uid, "Someone")
            session.playback = NS(play=AsyncMock(return_value=True), stop=AsyncMock(),
                                  vc=NS(is_playing=lambda: False), source=None)
            session.synthesize = AsyncMock(return_value=b"audio")
            session.respond = fake_respond

            # Control: when no contributor changed, Kit's reply receives Pearl's line as before.
            session.note_line(2, "My appointment is on Tuesday.")
            session.note_line(1, "Scara, what did Pearl just say?")
            await session.answer(1, "Scara, what did Pearl just say?", session.generation, session.epochs[1])
            assert len(seen_contexts) == 1
            assert "appointment" in seen_contexts[0][2]

            # Repro: hold AI provider busy, complete Pearl's deletion, confirm lines are gone, release provider.
            seen_contexts.clear()
            await session.provider_slots["llm"].acquire()
            try:
                answer_task = asyncio.create_task(
                    session.answer(1, "Scara, what did Pearl just say?", session.generation, session.epochs[1])
                )
                await asyncio.sleep(0.05)  # answer has built the transcript and is waiting on the LLM slot
                assert (await deletion.run(2)).complete
                assert "appointment" not in session.call_transcript()
            finally:
                session.provider_slots["llm"].release()
            await asyncio.wait_for(answer_task, 5)
            assert len(seen_contexts) == 1
            assert "appointment" not in seen_contexts[0][2]

            # Real integration -> bot.get_response paused in _load_response_context while Pearl is deleted.
            monkeypatch.setattr(runtime, "mem", memory)
            monkeypatch.setattr(runtime, "PRIVACY_DELETION", deletion)
            monkeypatch.setattr(runtime, "_learn_user_state", AsyncMock())
            monkeypatch.setattr(runtime, "_self_model_policy", lambda: NS(observe=AsyncMock()))
            ai_prompts = []

            def fake_create(**kwargs):
                ai_prompts.append(kwargs["messages"])
                return NS(choices=[NS(message=NS(content="Nothing worth repeating."))])

            monkeypatch.setattr(runtime.ai, "_clients", [NS(chat=NS(completions=NS(create=fake_create)))])
            monkeypatch.setattr(runtime.ai, "_idx", 0)

            loading, resume = asyncio.Event(), asyncio.Event()
            real_load = runtime._load_response_context

            async def paused_load(request, user, interaction):
                loading.set()
                await resume.wait()
                ctx_obj = runtime._minimal_response_context(request, user, interaction)
                ctx_obj.channel_prompt = await runtime._channel_context_for(request)
                runtime._assemble_response_prompt(ctx_obj)
                return ctx_obj

            monkeypatch.setattr(runtime, "_load_response_context", paused_load)
            service.respond = runtime.get_response

            # Re-add Pearl's line and restart a fresh service so session.respond is integration's real respond.
            service2, ctx2, _ = _started_voice(monkeypatch)
            service2.mem = memory
            service2.privacy = deletion
            service2.respond = runtime.get_response
            deletion.stages["voice_call_transcript"] = service2.forget_call_lines
            try:
                await service2.command(ctx2, "start")
                session2 = service2.sessions[5]
                session2.participants.update({1, 2})
                session2.name_of = lambda uid: {1: "Kit", 2: "Pearl"}.get(uid, "Someone")
                session2.playback = NS(play=AsyncMock(return_value=True), stop=AsyncMock(),
                                       vc=NS(is_playing=lambda: False), source=None)
                session2.synthesize = AsyncMock(return_value=b"audio")
                ctx2.guild.get_member = lambda uid: NS(
                    id=uid, display_name={1: "Kit", 2: "Pearl"}.get(uid, "Someone"),
                    mention=f"<@{uid}>", __str__=lambda self: "member",
                )
                await memory.upsert_user(2, "pearl", "Pearl")
                session2.note_line(2, "My appointment is on Tuesday.")
                session2.note_line(1, "Scara, what did Pearl just say?")
                task2 = asyncio.create_task(
                    session2.answer(1, "Scara, what did Pearl just say?", session2.generation, session2.epochs[1])
                )
                await asyncio.wait_for(loading.wait(), 5)
                assert (await deletion.run(2)).complete
                assert "appointment" not in session2.call_transcript()
                resume.set()
                await asyncio.wait_for(task2, 5)
                assert len(ai_prompts) == 1
                assert all("appointment" not in m["content"] for m in ai_prompts[0])

                # Fail closed when rebuilding is not possible (session stopped before provider call).
                ai_prompts.clear()
                loading.clear()
                resume.clear()
                await memory.upsert_user(2, "pearl", "Pearl")
                session2.note_line(2, "My appointment is on Wednesday.")
                session2.note_line(1, "Scara, remind me what Pearl said.")
                task3 = asyncio.create_task(
                    session2.answer(1, "Scara, remind me what Pearl said.", session2.generation, session2.epochs[1])
                )
                await asyncio.wait_for(loading.wait(), 5)
                assert (await deletion.run(2)).complete
                session2.active = False  # rebuilding is now impossible
                resume.set()
                await asyncio.wait_for(task3, 5)
                assert ai_prompts == []
            finally:
                monkeypatch.setattr(runtime, "_load_response_context", real_load)
                await service2.close()
                await service2.bot.close()
        finally:
            await service.close()
            await service.bot.close()

    asyncio.run(check())


def test_speech_recorded_during_deletion_never_survives_into_transcript_or_features(monkeypatch, tmp_path):
    """ASTRA (2687a99) #2: speech accepted while a deletion is running (after forget_call_lines has run) and
    transcribed after the deletion completes must not enter call_log, features, or respond."""
    from privacy_deletion import PrivacyDeletionCoordinator

    async def check():
        service, ctx, _ = _started_voice(monkeypatch)
        memory = _memory(tmp_path)
        await memory.init()
        await memory.upsert_user(2, "pearl", "Pearl")
        after_forget, release_deletion = asyncio.Event(), asyncio.Event()

        async def pause_after_forget(uid):
            after_forget.set()
            await release_deletion.wait()

        deletion = PrivacyDeletionCoordinator(memory.db_path, {
            "memory_local": memory.reset_user_local,
            "voice_call_transcript": service.forget_call_lines,
            "late_stage": pause_after_forget,
        })
        service.privacy = deletion
        try:
            await service.command(ctx, "start")
            session = service.sessions[5]
            session.participants.add(2)
            session.segmenter = NS(users={}, metrics={}, speaking=lambda: set())
            stt_started, release_stt = asyncio.Event(), asyncio.Event()

            async def slow_stt(pcm, **kwargs):
                stt_started.set()
                await release_stt.wait()
                return pcm.decode()

            session.stt = NS(transcribe=slow_stt)
            session.feature_router = NS(
                handle_event=AsyncMock(return_value={}),
                permit=AsyncMock(return_value=True),
                revoke=Mock(),
            )
            session.respond = AsyncMock(return_value="Fine.")
            worker = asyncio.create_task(session.transcribe_loop())
            try:
                wiping = asyncio.create_task(deletion.run(2))
                await asyncio.wait_for(after_forget.wait(), 5)
                assert deletion.deleting(2) and await deletion.is_pending(2)

                _hear(session, 2, "My appointment with Dr. Pearl is on Thursday.")
                await asyncio.wait_for(stt_started.wait(), 5)

                release_deletion.set()
                assert (await asyncio.wait_for(wiping, 5)).complete
                assert not deletion.deleting(2) and not await deletion.is_pending(2)

                release_stt.set()
                await asyncio.sleep(0.15)
                assert "Dr. Pearl" not in session.call_transcript()
                assert all("Dr. Pearl" not in text for _, _, text in session.call_log)
                session.feature_router.handle_event.assert_not_awaited()
                session.respond.assert_not_awaited()
            finally:
                release_deletion.set()
                release_stt.set()
                await _stop(session, worker)
        finally:
            await service.close()
            await service.bot.close()

    asyncio.run(check())


def test_spoken_leave_during_deletion_still_makes_him_leave(monkeypatch, tmp_path):
    """ASTRA (2687a99) #2: a spoken leave command said while a deletion is running must still make him leave."""
    from privacy_deletion import PrivacyDeletionCoordinator

    async def check():
        service, ctx, _ = _started_voice(monkeypatch)
        memory = _memory(tmp_path)
        await memory.init()
        after_forget, release_deletion = asyncio.Event(), asyncio.Event()

        async def pause_after_forget(uid):
            after_forget.set()
            await release_deletion.wait()

        deletion = PrivacyDeletionCoordinator(memory.db_path, {
            "memory_local": memory.reset_user_local,
            "voice_call_transcript": service.forget_call_lines,
            "late_stage": pause_after_forget,
        })
        service.privacy = deletion
        try:
            await service.command(ctx, "start")
            session = service.sessions[5]
            session.participants.add(2)
            session.segmenter = NS(users={}, metrics={}, speaking=lambda: set())
            session.stt = NS(transcribe=AsyncMock(side_effect=lambda pcm, **kw: pcm.decode()))
            leave_spy = AsyncMock()
            session.on_spoken_leave = leave_spy
            session.feature_router = NS(
                handle_event=AsyncMock(return_value={}),
                permit=AsyncMock(return_value=True),
                revoke=Mock(),
            )
            worker = asyncio.create_task(session.transcribe_loop())
            try:
                wiping = asyncio.create_task(deletion.run(2))
                await asyncio.wait_for(after_forget.wait(), 5)
                assert deletion.deleting(2) and await deletion.is_pending(2)

                _hear(session, 2, "Scaramouche, leave the voice channel.")
                for _ in range(100):
                    if session.leave_requested:
                        break
                    await asyncio.sleep(0.02)
                assert session.leave_requested
                leave_spy.assert_awaited_once_with(2)
                assert not session.call_log
                session.feature_router.handle_event.assert_not_awaited()
            finally:
                release_deletion.set()
                await asyncio.gather(wiping, return_exceptions=True)
                await _stop(session, worker)
        finally:
            await service.close()
            await service.bot.close()

    asyncio.run(check())


def test_stt_never_resends_deleted_audio_after_rate_limit(monkeypatch, tmp_path):
    """ASTRA (2687a99) #3: if the first STT attempt hits 429 and deletion completes before the backup key attempt,
    the backup key must never resend the deleted audio (including on continuation audio)."""
    import aiohttp

    from privacy_deletion import PrivacyDeletionCoordinator

    async def check():
        service, ctx, _ = _started_voice(monkeypatch)
        memory = _memory(tmp_path)
        await memory.init()
        deletion = PrivacyDeletionCoordinator(memory.db_path, {
            "memory_local": memory.reset_user_local,
            "voice_call_transcript": service.forget_call_lines,
        })
        service.privacy = deletion
        requests_made = []
        first_hit, release_429 = asyncio.Event(), asyncio.Event()

        class FakeResponse:
            def __init__(self, status):
                self.status = status
                self.content = NS(read=AsyncMock(side_effect=[b'{"text":"secret appointment"}', b""]))

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        class FakeClient:
            def __init__(self, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            def post(self, url, headers=None, data=None):
                auth = (headers or {}).get("Authorization", "")
                requests_made.append(auth)
                if len(requests_made) == 1:
                    first_hit.set()

                    class Paused429(FakeResponse):
                        async def __aenter__(self):
                            await release_429.wait()
                            return self

                    return Paused429(429)
                return FakeResponse(200)

        monkeypatch.setattr(aiohttp, "ClientSession", FakeClient)
        try:
            await service.command(ctx, "start")
            session = service.sessions[5]
            session.participants.add(2)
            session.segmenter = NS(users={}, metrics={}, speaking=lambda: set())
            session.stt = GroqSTT("key-1", ("key-2",))
            session.feature_router = NS(
                handle_event=AsyncMock(return_value={}),
                permit=AsyncMock(return_value=True),
                revoke=Mock(),
            )
            session.respond = AsyncMock(return_value="Fine.")
            worker = asyncio.create_task(session.transcribe_loop())
            try:
                now = time.monotonic()
                session.enqueue(Utterance(2, bytes(640), now - 0.3, now))
                await asyncio.wait_for(first_hit.wait(), 5)
                assert (await deletion.run(2)).complete
                release_429.set()
                await asyncio.sleep(0.15)
                assert requests_made == ["Bearer key-1"]
                assert not session.call_log
                session.feature_router.handle_event.assert_not_awaited()
                session.respond.assert_not_awaited()
            finally:
                release_429.set()
                await _stop(session, worker)
        finally:
            await service.close()
            await service.bot.close()

    asyncio.run(check())


def test_duckduckgo_never_retries_withdrawn_search_on_second_endpoint(monkeypatch, tmp_path):
    """ASTRA (2687a99) #4: pausing the first DuckDuckGo endpoint while deletion completes and returning 503 must
    never send the withdrawn query to the second endpoint."""
    import aiohttp

    import grounded_search
    from privacy_deletion import PrivacyDeletionCoordinator

    async def check():
        grounded_search.clear_search_caches()
        memory = _memory(tmp_path)
        await memory.init()
        deletion = PrivacyDeletionCoordinator(memory.db_path, {"memory_local": memory.reset_user_local})
        epoch = deletion.write_epoch(7)
        still = lambda: not deletion.deleting(7) and deletion.write_epoch(7) == epoch

        requested_urls = []
        first_entered, release_first = asyncio.Event(), asyncio.Event()

        class FakeResponse:
            def __init__(self, status, body=""):
                self.status = status
                self._body = body

            async def text(self, errors="replace"):
                return self._body

            async def __aenter__(self):
                if len(requested_urls) == 1:
                    first_entered.set()
                    await release_first.wait()
                return self

            async def __aexit__(self, *args):
                return False

        class FakeSession:
            def __init__(self, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            def get(self, url, params=None):
                requested_urls.append(url)
                return FakeResponse(503 if len(requested_urls) == 1 else 200)

        monkeypatch.setattr(aiohttp, "ClientSession", FakeSession)
        task = asyncio.create_task(
            grounded_search.search_with_fallback(
                "my dentist appointment Tuesday",
                providers=[grounded_search.DuckDuckGoHTMLProvider()],
                still=still,
            )
        )
        await asyncio.wait_for(first_entered.wait(), 5)
        assert (await deletion.run(7)).complete
        release_first.set()
        results, provider_name, _ = await asyncio.wait_for(task, 5)
        assert results == []
        assert provider_name == "none"
        assert requested_urls == [grounded_search.DuckDuckGoHTMLProvider.endpoints[0]]

    asyncio.run(check())


def test_page_retrieval_stops_after_deletion_during_dns_resolution(monkeypatch, tmp_path):
    """ASTRA (2687a99) #5a: deletion completing while fetch_public_page resolves DNS must prevent the HTTP request."""
    import aiohttp

    import grounded_search
    from privacy_deletion import PrivacyDeletionCoordinator

    async def check():
        grounded_search.clear_search_caches()
        memory = _memory(tmp_path)
        await memory.init()
        deletion = PrivacyDeletionCoordinator(memory.db_path, {"memory_local": memory.reset_user_local})
        epoch = deletion.write_epoch(7)
        still = lambda: not deletion.deleting(7) and deletion.write_epoch(7) == epoch

        in_dns, release_dns = asyncio.Event(), asyncio.Event()
        resolve_calls = [0]
        http_gets = []

        async def slow_resolver(host):
            resolve_calls[0] += 1
            # First call is _filter_safe_results; second call is fetch_public_page.
            if resolve_calls[0] == 2:
                in_dns.set()
                await release_dns.wait()
            return ["93.184.216.34"]

        class FakeProvider:
            name = "fake"

            async def search(self, query, limit, *, still=None):
                return [grounded_search.SearchResult(
                    "Kyoto Clinic", "https://example.com/clinic", "example.com", "Open Tuesday", provider="fake",
                )]

        class FakeSession:
            def __init__(self, **kwargs):
                pass

            def get(self, url, allow_redirects=False):
                http_gets.append(url)
                raise AssertionError("HTTP request started after deletion during DNS resolution")

            async def close(self):
                pass

        monkeypatch.setattr(aiohttp, "ClientSession", FakeSession)
        task = asyncio.create_task(
            grounded_search.build_grounding_bundle(
                "kyoto clinic hours",
                providers=[FakeProvider()],
                resolver=slow_resolver,
                still=still,
            )
        )
        await asyncio.wait_for(in_dns.wait(), 5)
        assert (await deletion.run(7)).complete
        release_dns.set()
        await asyncio.wait_for(task, 5)
        assert http_gets == []

    asyncio.run(check())


def test_page_retrieval_stops_after_deletion_during_redirect(monkeypatch, tmp_path):
    """ASTRA (2687a99) #5b: deletion completing while a page request returns a redirect must prevent the next hop."""
    import aiohttp

    import grounded_search
    from privacy_deletion import PrivacyDeletionCoordinator

    async def check():
        grounded_search.clear_search_caches()
        memory = _memory(tmp_path)
        await memory.init()
        deletion = PrivacyDeletionCoordinator(memory.db_path, {"memory_local": memory.reset_user_local})
        epoch = deletion.write_epoch(7)
        still = lambda: not deletion.deleting(7) and deletion.write_epoch(7) == epoch

        first_hop, release_hop = asyncio.Event(), asyncio.Event()
        http_gets = []

        async def fast_resolver(host):
            return ["93.184.216.34"]

        class FakeProvider:
            name = "fake"

            async def search(self, query, limit, *, still=None):
                return [grounded_search.SearchResult(
                    "Kyoto Clinic", "https://example.com/start", "example.com", "Open Tuesday", provider="fake",
                )]

        class FakeResponse:
            def __init__(self, url):
                self._url = url
                self.status = 302 if url.endswith("/start") else 200
                self.headers = (
                    {"Location": "https://example.com/final"}
                    if self.status == 302
                    else {"Content-Type": "text/html"}
                )
                self.charset = "utf-8"

            async def __aenter__(self):
                if self._url.endswith("/start"):
                    first_hop.set()
                    await release_hop.wait()
                return self

            async def __aexit__(self, *args):
                return False

        class FakeSession:
            def __init__(self, **kwargs):
                pass

            def get(self, url, allow_redirects=False):
                http_gets.append(url)
                return FakeResponse(url)

            async def close(self):
                pass

        monkeypatch.setattr(aiohttp, "ClientSession", FakeSession)
        task = asyncio.create_task(
            grounded_search.build_grounding_bundle(
                "kyoto clinic hours",
                providers=[FakeProvider()],
                resolver=fast_resolver,
                still=still,
            )
        )
        await asyncio.wait_for(first_hop.wait(), 5)
        assert (await deletion.run(7)).complete
        release_hop.set()
        await asyncio.wait_for(task, 5)
        assert http_gets == ["https://example.com/start"]

    asyncio.run(check())


@pytest.mark.parametrize("command_text", [
    "!search my dentist appointment Tuesday",
    "!solve my dentist appointment Tuesday",
])
def test_search_and_solve_commands_respect_original_message_deletion_epoch(runtime, monkeypatch, tmp_path, command_text):
    """ASTRA (2687a99) #6: through the real Discord command dispatcher, pausing _setup during !search or !solve
    while a SQLite deletion runs must stop both the search provider and AI provider from receiving the request."""
    from privacy_deletion import PrivacyDeletionCoordinator
    from test_audit_fixes import _guild_message

    async def check():
        memory = _memory(tmp_path)
        await memory.init()
        await memory.upsert_user(7, "seven", "Seven")
        deletion = PrivacyDeletionCoordinator(memory.db_path, {
            "memory_local": memory.reset_user_local,
            "memory_shared": memory.reset_user_shared,
        })
        deletion.settle_seconds = 0.05
        monkeypatch.setattr(runtime.bot._connection, "user", NS(id=999, bot=True), raising=False)
        monkeypatch.setattr(runtime, "mem", memory)
        monkeypatch.setattr(runtime, "PRIVACY_DELETION", deletion)
        monkeypatch.setattr(runtime, "VOICE_COMMANDS",
                            NS(maybe_leave=AsyncMock(return_value=False), maybe_join=AsyncMock(return_value=False)))
        monkeypatch.setattr(runtime, "_learn_user_state", AsyncMock())
        monkeypatch.setattr(runtime, "_self_model_policy", lambda: NS(observe=AsyncMock()))
        monkeypatch.setattr(runtime, "_retrieve_memory_context", AsyncMock(return_value=NS(fragments=[], selected=[])))
        monkeypatch.setattr(runtime, "_partner_prompt_context", AsyncMock(return_value=""))
        monkeypatch.setattr(runtime, "_duo_prompt_context", AsyncMock(return_value=""))
        monkeypatch.setattr(runtime, "_recent_reply_context", AsyncMock(return_value=([], runtime.PatternScopeSamples())))
        monkeypatch.setattr(runtime.self_store, "context",
                            AsyncMock(return_value=NS(prompt_fragment=lambda: "", dimensions={})))
        search_spy = AsyncMock(return_value=NS(
            sources=(), source_list="", factual_context="", confidence="NONE", current_info_requested=False,
        ))
        monkeypatch.setattr(runtime, "_grounded_search_bundle", search_spy)
        ai_calls = []

        def fake_create(**kwargs):
            ai_calls.append(kwargs["messages"])
            return NS(choices=[NS(message=NS(content="Found it."))])

        monkeypatch.setattr(runtime.ai, "_clients", [NS(chat=NS(completions=NS(create=fake_create)))])
        monkeypatch.setattr(runtime.ai, "_idx", 0)
        safe_reply_spy = AsyncMock()
        monkeypatch.setattr(runtime, "safe_reply", safe_reply_spy)

        in_setup, release_setup = asyncio.Event(), asyncio.Event()
        real_setup = runtime._setup

        async def paused_setup(ctx):
            in_setup.set()
            await release_setup.wait()
            return await real_setup(ctx)

        monkeypatch.setattr(runtime, "_setup", paused_setup)

        msg_id = 9101 if command_text.startswith("!search") else 9102
        runtime._processed_msgs.discard(msg_id)
        message = _guild_message(runtime, msg_id, command_text)
        message.channel.permissions_for = lambda member: NS(
            view_channel=True, send_messages=True, read_message_history=True,
        )
        dispatch_task = asyncio.create_task(runtime._dispatch_message(message))
        await asyncio.wait_for(in_setup.wait(), 5)
        await deletion.run(7)
        release_setup.set()
        await asyncio.wait_for(dispatch_task, 5)
        await _until_finished(deletion, 7)

        search_spy.assert_not_awaited()
        assert ai_calls == []
        safe_reply_spy.assert_not_awaited()
        assert _rows_about((memory.db_path, memory.shared_db_path), 7) == {}

    asyncio.run(check())


@pytest.mark.parametrize("command_text", [
    "!lore my secret calendar note",
    "!dm my secret calendar note",
    "!both my secret calendar note",
])
def test_other_get_response_commands_respect_original_message_deletion_epoch(runtime, monkeypatch, tmp_path, command_text):
    """ASTRA (2687a99) #6 sweep: other commands that await before calling get_response must also carry the
    original epoch and skip provider calls, delivery, and saves after deletion."""
    from privacy_deletion import PrivacyDeletionCoordinator
    from test_audit_fixes import _guild_message

    async def check():
        memory = _memory(tmp_path)
        await memory.init()
        await memory.upsert_user(7, "seven", "Seven")
        deletion = PrivacyDeletionCoordinator(memory.db_path, {
            "memory_local": memory.reset_user_local,
            "memory_shared": memory.reset_user_shared,
        })
        deletion.settle_seconds = 0.05
        monkeypatch.setattr(runtime.bot._connection, "user", NS(id=999, bot=True), raising=False)
        monkeypatch.setattr(runtime, "mem", memory)
        monkeypatch.setattr(runtime, "PRIVACY_DELETION", deletion)
        monkeypatch.setattr(runtime, "VOICE_COMMANDS",
                            NS(maybe_leave=AsyncMock(return_value=False), maybe_join=AsyncMock(return_value=False)))
        monkeypatch.setattr(runtime, "_learn_user_state", AsyncMock())
        monkeypatch.setattr(runtime, "_self_model_policy", lambda: NS(observe=AsyncMock()))
        monkeypatch.setattr(runtime, "_retrieve_memory_context", AsyncMock(return_value=NS(fragments=[], selected=[])))
        monkeypatch.setattr(runtime, "_partner_prompt_context", AsyncMock(return_value=""))
        monkeypatch.setattr(runtime, "_duo_prompt_context", AsyncMock(return_value=""))
        monkeypatch.setattr(runtime, "_recent_reply_context", AsyncMock(return_value=([], runtime.PatternScopeSamples())))
        monkeypatch.setattr(runtime.self_store, "context",
                            AsyncMock(return_value=NS(prompt_fragment=lambda: "", dimensions={})))
        ai_calls = []

        def fake_create(**kwargs):
            ai_calls.append(kwargs["messages"])
            return NS(choices=[NS(message=NS(content="Fine."))])

        monkeypatch.setattr(runtime.ai, "_clients", [NS(chat=NS(completions=NS(create=fake_create)))])
        monkeypatch.setattr(runtime.ai, "_idx", 0)
        safe_reply_spy = AsyncMock()
        monkeypatch.setattr(runtime, "safe_reply", safe_reply_spy)

        in_setup, release_setup = asyncio.Event(), asyncio.Event()
        real_setup = runtime._setup

        async def paused_setup(ctx):
            in_setup.set()
            await release_setup.wait()
            return await real_setup(ctx)

        monkeypatch.setattr(runtime, "_setup", paused_setup)
        msg_id = 9110 + len(command_text)
        runtime._processed_msgs.discard(msg_id)
        message = _guild_message(runtime, msg_id, command_text)
        message.author.send = AsyncMock()
        message.add_reaction = AsyncMock()
        message.channel.permissions_for = lambda member: NS(
            view_channel=True, send_messages=True, read_message_history=True,
        )
        dispatch_task = asyncio.create_task(runtime._dispatch_message(message))
        await asyncio.wait_for(in_setup.wait(), 5)
        await deletion.run(7)
        release_setup.set()
        await asyncio.wait_for(dispatch_task, 5)
        await _until_finished(deletion, 7)

        assert ai_calls == []
        safe_reply_spy.assert_not_awaited()
        message.author.send.assert_not_awaited()
        assert _rows_about((memory.db_path, memory.shared_db_path), 7) == {}

    asyncio.run(check())


def test_relationship_summary_never_sends_withdrawn_history_to_ai(runtime, monkeypatch, tmp_path):
    """ASTRA (2687a99) #7: pausing recent-reply loading (or recent-message loading) during relationship summary
    generation while deletion starts must prevent withdrawn history from reaching the AI or being saved."""
    from interaction_policy import InteractionContext
    from privacy_deletion import PrivacyDeletionCoordinator

    async def check():
        memory = _memory(tmp_path)
        await memory.init()
        await memory.track_channel(44, 30)
        await memory.upsert_user(7, "seven", "Seven")
        await memory.add_message(7, 44, "user", "my calendar had a dentist visit on Friday")
        deletion = PrivacyDeletionCoordinator(memory.db_path, {
            "memory_local": memory.reset_user_local,
            "memory_shared": memory.reset_user_shared,
        })
        monkeypatch.setattr(runtime, "mem", memory)
        monkeypatch.setattr(runtime, "PRIVACY_DELETION", deletion)
        monkeypatch.setattr(runtime, "_public_channel_ids", lambda member_id=None: {44})
        monkeypatch.setattr(memory, "needs_summary", AsyncMock(return_value=True))
        monkeypatch.setattr(memory, "claim_anniversary", AsyncMock(return_value=0))
        monkeypatch.setattr(memory, "should_greet", AsyncMock(return_value=False))

        ai_prompts = []

        def fake_create(**kwargs):
            ai_prompts.append(kwargs["messages"])
            return NS(choices=[NS(message=NS(
                content="They mentioned a dentist visit on Friday and keep coming back to talk."
            ))])

        monkeypatch.setattr(runtime.ai, "_clients", [NS(chat=NS(completions=NS(create=fake_create)))])
        monkeypatch.setattr(runtime.ai, "_idx", 0)
        save_summary_spy = AsyncMock(wraps=memory.save_summary)
        monkeypatch.setattr(memory, "save_summary", save_summary_spy)

        paused, resume = asyncio.Event(), asyncio.Event()

        async def slow_samples():
            paused.set()
            await resume.wait()
            return []

        monkeypatch.setattr(runtime, "_recent_reply_samples", slow_samples)
        interaction = InteractionContext(user_id=7, channel_id=44)
        interaction.privacy_epoch = deletion.write_epoch(7)
        message = NS(
            id=501,
            author=NS(id=7, display_name="Seven", mention="<@7>"),
            channel=NS(id=44, send=AsyncMock()),
            guild=NS(id=30),
        )
        prepared = NS(
            user_id=7, channel_id=44, message_count=30, milestone=0, romance=False,
            user={"affection": 10, "mood": 0}, content="hello",
        )

        # Case 1: paused inside qai._recent_reply_samples during summary generation.
        task = asyncio.create_task(runtime._handle_pre_response_ownership(message, interaction, prepared))
        await asyncio.wait_for(paused.wait(), 5)
        assert (await deletion.run(7)).complete
        resume.set()
        await asyncio.wait_for(task, 5)

        assert ai_prompts == []
        save_summary_spy.assert_not_awaited()
        assert _rows_about((memory.db_path, memory.shared_db_path), 7) == {}

        # Case 2: paused inside mem.get_recent_messages during summary generation.
        await memory.upsert_user(7, "seven", "Seven")
        await memory.add_message(7, 44, "user", "my calendar had a dentist visit on Friday")
        paused2, resume2 = asyncio.Event(), asyncio.Event()
        real_recent = memory.get_recent_messages

        async def slow_recent(*args, **kwargs):
            rows = await real_recent(*args, **kwargs)
            paused2.set()
            await resume2.wait()
            return rows

        monkeypatch.setattr(memory, "get_recent_messages", slow_recent)
        monkeypatch.setattr(runtime, "_recent_reply_samples", AsyncMock(return_value=[]))
        interaction2 = InteractionContext(user_id=7, channel_id=44)
        interaction2.privacy_epoch = deletion.write_epoch(7)
        task2 = asyncio.create_task(runtime._handle_pre_response_ownership(message, interaction2, prepared))
        await asyncio.wait_for(paused2.wait(), 5)
        assert (await deletion.run(7)).complete
        resume2.set()
        await asyncio.wait_for(task2, 5)

        assert ai_prompts == []
        save_summary_spy.assert_not_awaited()
        assert _rows_about((memory.db_path, memory.shared_db_path), 7) == {}

    asyncio.run(check())


@pytest.mark.parametrize("kind", ["milestone", "greeting"])
def test_milestone_and_greeting_never_call_ai_after_deletion(runtime, monkeypatch, tmp_path, kind):
    """ASTRA (2687a99) #7: milestone and greeting qai calls must also carry still and skip AI, send, and writes
    once deletion starts."""
    from datetime import datetime
    from interaction_policy import InteractionContext
    from privacy_deletion import PrivacyDeletionCoordinator

    async def check():
        memory = _memory(tmp_path)
        await memory.init()
        await memory.upsert_user(7, "seven", "Seven")
        deletion = PrivacyDeletionCoordinator(memory.db_path, {
            "memory_local": memory.reset_user_local,
            "memory_shared": memory.reset_user_shared,
        })
        monkeypatch.setattr(runtime, "mem", memory)
        monkeypatch.setattr(runtime, "PRIVACY_DELETION", deletion)
        monkeypatch.setattr(memory, "claim_anniversary", AsyncMock(return_value=0))
        monkeypatch.setattr(memory, "should_greet", AsyncMock(return_value=(kind == "greeting")))
        monkeypatch.setattr(memory, "needs_summary", AsyncMock(return_value=False))
        mark_greeted_spy = AsyncMock(wraps=memory.mark_greeted)
        monkeypatch.setattr(memory, "mark_greeted", mark_greeted_spy)
        monkeypatch.setattr(runtime, "datetime", NS(now=lambda: datetime(2026, 12, 8, 8, 0, 0)))

        ai_prompts = []

        def fake_create(**kwargs):
            ai_prompts.append(kwargs["messages"])
            return NS(choices=[NS(message=NS(content="Don't flatter yourself."))])

        monkeypatch.setattr(runtime.ai, "_clients", [NS(chat=NS(completions=NS(create=fake_create)))])
        monkeypatch.setattr(runtime.ai, "_idx", 0)

        paused, resume = asyncio.Event(), asyncio.Event()

        async def slow_samples():
            paused.set()
            await resume.wait()
            return []

        monkeypatch.setattr(runtime, "_recent_reply_samples", slow_samples)
        interaction = InteractionContext(user_id=7, channel_id=44)
        interaction.privacy_epoch = deletion.write_epoch(7)
        message = NS(
            id=502,
            author=NS(id=7, display_name="Seven", mention="<@7>"),
            channel=NS(id=44, send=AsyncMock()),
            guild=NS(id=30),
        )
        prepared = NS(
            user_id=7, channel_id=44, message_count=100,
            milestone=100 if kind == "milestone" else 0,
            romance=(kind == "greeting"),
            user={"affection": 10, "mood": 0}, content="hello",
        )

        task = asyncio.create_task(runtime._handle_pre_response_ownership(message, interaction, prepared))
        await asyncio.wait_for(paused.wait(), 5)
        assert (await deletion.run(7)).complete
        resume.set()
        await asyncio.wait_for(task, 5)

        assert ai_prompts == []
        message.channel.send.assert_not_awaited()
        mark_greeted_spy.assert_not_awaited()
        assert _rows_about((memory.db_path, memory.shared_db_path), 7) == {}

    asyncio.run(check())


def test_topic_forget_prevents_delayed_feature_from_restoring_mockingbird_cache(monkeypatch, tmp_path):
    """ASTRA (2687a99) #8: pausing feature processing during social-memory retrieval while !forget <topic>'s
    cleanup runs must prevent the delayed feature from restoring Mockingbird's cache."""
    from privacy_deletion import PrivacyDeletionCoordinator
    from voice_conversation.features import AdvancedVC
    from voice_conversation.social_store import PREFERENCES

    async def check():
        service, ctx, _ = _started_voice(monkeypatch)
        memory = _memory(tmp_path)
        await memory.init()
        await memory.upsert_user(2, "pearl", "Pearl")
        service.mem = memory
        cfg = {
            "guilds": {
                "5": {
                    "enabled": True,
                    "allowed_voice_channels": [10],
                    "allowed_game_channels": [20],
                    "features": {
                        k: True for k in ("mockingbird", "duo", "interrogate", "escape", "soundboard", "awareness")
                    },
                }
            }
        }
        features = AdvancedVC(service, cfg)
        await features.store.init()
        service.features = features
        for key in PREFERENCES:
            await features.store.preference(2, key, True)
        deletion = PrivacyDeletionCoordinator(memory.db_path, {
            "voice_social": features.forget_user,
            "voice_call_transcript": service.forget_call_lines,
        })
        service.privacy = deletion
        try:
            await service.command(ctx, "start")
            session = service.sessions[5]
            session.participants.add(2)
            router = session.feature_router
            router.mock_mode = "PARTY"

            real_recall = features.store.recall
            paused, release = asyncio.Event(), asyncio.Event()

            async def slow_recall(uid, gid):
                paused.set()
                await release.wait()
                return await real_recall(uid, gid)

            features.store.recall = slow_recall
            epoch_before = session.epochs[2]
            task = asyncio.create_task(
                session.feature_event("utterance_completed", 2, "Guys, maybe we should fight the boss first.")
            )
            await asyncio.wait_for(paused.wait(), 5)

            # Exact cleanup used by !forget <topic> (note: does NOT bump PRIVACY_DELETION.write_epoch).
            await features.forget_user(2)
            await service.forget_call_lines(2)
            assert 2 not in router.last
            assert session.epochs[2] > epoch_before

            release.set()
            await asyncio.wait_for(task, 5)
            assert 2 not in router.last
            # Even if they later re-enable party preferences, the forgotten line is gone and cannot be parodied.
            for key in PREFERENCES:
                await features.store.preference(2, key, True)
            assert await router.mock(2) == ""
        finally:
            await service.close()
            await service.bot.close()

    asyncio.run(check())


def test_consent_revocation_prevents_delayed_feature_from_restoring_mockingbird_cache(monkeypatch, tmp_path):
    """ASTRA (2687a99) #8: consent revocation (even followed by re-consent) while feature processing is paused
    must prevent the earlier utterance from restoring Mockingbird's cache."""
    from privacy_deletion import PrivacyDeletionCoordinator
    from voice_conversation.features import AdvancedVC
    from voice_conversation.social_store import PREFERENCES

    async def check():
        service, ctx, _ = _started_voice(monkeypatch)
        memory = _memory(tmp_path)
        await memory.init()
        await memory.upsert_user(2, "pearl", "Pearl")
        service.mem = memory
        cfg = {
            "guilds": {
                "5": {
                    "enabled": True,
                    "allowed_voice_channels": [10],
                    "allowed_game_channels": [20],
                    "features": {
                        k: True for k in ("mockingbird", "duo", "interrogate", "escape", "soundboard", "awareness")
                    },
                }
            }
        }
        features = AdvancedVC(service, cfg)
        await features.store.init()
        service.features = features
        for key in PREFERENCES:
            await features.store.preference(2, key, True)
        service.privacy = PrivacyDeletionCoordinator(memory.db_path, {})
        try:
            await service.command(ctx, "start")
            session = service.sessions[5]
            session.participants.add(2)
            router = session.feature_router
            router.mock_mode = "PARTY"

            real_recall = features.store.recall
            paused, release = asyncio.Event(), asyncio.Event()

            async def slow_recall(uid, gid):
                paused.set()
                await release.wait()
                return await real_recall(uid, gid)

            features.store.recall = slow_recall
            epoch_before = session.epochs[2]
            task = asyncio.create_task(
                session.feature_event("utterance_completed", 2, "Guys, maybe we should fight the boss first.")
            )
            await asyncio.wait_for(paused.wait(), 5)

            session.consent(2, False)
            assert 2 not in router.last
            assert session.epochs[2] > epoch_before
            # Even if they rejoin/re-consent before recall resumes, the pre-revocation utterance must not restore cache.
            session.consent(2, True)

            release.set()
            await asyncio.wait_for(task, 5)
            assert 2 not in router.last
            assert await router.mock(2) == ""
        finally:
            await service.close()
            await service.bot.close()

    asyncio.run(check())


# ── Follow-up audit around the 2687a99 fixes ─────────────────────────────────
def test_media_handlers_never_send_withdrawn_image_or_video_to_vision_ai(runtime, monkeypatch, tmp_path):
    """Audit gap: _handle_image_media and _handle_video_media awaited attachment downloads / frame extraction
    and then sent user media and captions to external vision AI providers and Discord after deletion."""
    from interaction_policy import InteractionContext
    from privacy_deletion import PrivacyDeletionCoordinator

    async def check():
        memory = _memory(tmp_path)
        await memory.init()
        await memory.upsert_user(7, "seven", "Seven")
        deletion = PrivacyDeletionCoordinator(memory.db_path, {
            "memory_local": memory.reset_user_local,
            "memory_shared": memory.reset_user_shared,
        })
        monkeypatch.setattr(runtime, "mem", memory)
        monkeypatch.setattr(runtime, "PRIVACY_DELETION", deletion)
        monkeypatch.setattr(runtime, "maybe_react", AsyncMock())

        primary_vision = Mock(return_value="I see your calendar.")
        monkeypatch.setattr(runtime, "ask_character_bot", primary_vision)
        groq_calls = []

        def fake_create(**kwargs):
            groq_calls.append(kwargs["messages"])
            return NS(choices=[NS(message=NS(content="I see your video."))])

        monkeypatch.setattr(runtime.ai, "_clients", [NS(chat=NS(completions=NS(create=fake_create)))])
        monkeypatch.setattr(runtime.ai, "_idx", 0)

        # Case 1: image download paused while deletion completes -> neither vision provider nor reply runs.
        in_read, release_read = asyncio.Event(), asyncio.Event()

        async def slow_read(use_cached=True):
            in_read.set()
            await release_read.wait()
            return b"\x89PNG\r\n\x1a\nfake"

        image = NS(size=16, content_type="image/png", filename="calendar.png", read=slow_read)
        message = NS(
            id=601,
            author=NS(id=7, display_name="Seven", mention="<@7>"),
            channel=NS(id=44, send=AsyncMock()),
            guild=NS(id=30),
            attachments=[image],
            reply=AsyncMock(),
        )
        prepared = NS(
            user_id=7, channel_id=44, user={"mood": 0}, content="my dentist appointment",
            is_owner=False, is_dm=False, romance=False, reference_message=None,
        )
        interaction = InteractionContext(user_id=7, channel_id=44)
        interaction.privacy_epoch = deletion.write_epoch(7)

        task = asyncio.create_task(runtime._handle_image_media(message, interaction, prepared, image))
        await asyncio.wait_for(in_read.wait(), 5)
        assert (await deletion.run(7)).complete
        release_read.set()
        await asyncio.wait_for(task, 5)

        primary_vision.assert_not_called()
        assert groq_calls == []
        message.reply.assert_not_awaited()

        # Case 2: video download paused while deletion completes -> vision AI and reply never run.
        in_read.clear()
        release_read.clear()
        monkeypatch.setattr(runtime, "_extract_frames_blocking", lambda data, n: [(b"jpg", "image/jpeg")])
        video = NS(size=16, content_type="video/mp4", filename="clip.mp4", read=slow_read)
        message2 = NS(
            id=602,
            author=NS(id=7, display_name="Seven", mention="<@7>"),
            channel=NS(id=44, send=AsyncMock()),
            guild=NS(id=30),
            attachments=[video],
            reply=AsyncMock(),
        )
        interaction2 = InteractionContext(user_id=7, channel_id=44)
        interaction2.privacy_epoch = deletion.write_epoch(7)
        task2 = asyncio.create_task(runtime._handle_video_media(message2, interaction2, prepared, video))
        await asyncio.wait_for(in_read.wait(), 5)
        assert (await deletion.run(7)).complete
        release_read.set()
        await asyncio.wait_for(task2, 5)

        assert groq_calls == []
        assert message2.reply.await_count == 1  # only the initial "watching" ack before download

    asyncio.run(check())


def test_special_trigger_qai_and_mood_update_respect_deletion(runtime, monkeypatch, tmp_path):
    """Audit gap: _handle_special_trigger called qai without still and wrote mood without PRIVACY_DELETION.writes."""
    from interaction_policy import InteractionContext
    from privacy_deletion import PrivacyDeletionCoordinator

    async def check():
        memory = _memory(tmp_path)
        await memory.init()
        await memory.upsert_user(7, "seven", "Seven")
        deletion = PrivacyDeletionCoordinator(memory.db_path, {
            "memory_local": memory.reset_user_local,
            "memory_shared": memory.reset_user_shared,
        })
        monkeypatch.setattr(runtime, "mem", memory)
        monkeypatch.setattr(runtime, "PRIVACY_DELETION", deletion)
        ai_calls = []

        def fake_create(**kwargs):
            ai_calls.append(kwargs["messages"])
            return NS(choices=[NS(message=NS(content="Ridiculous."))])

        monkeypatch.setattr(runtime.ai, "_clients", [NS(chat=NS(completions=NS(create=fake_create)))])
        monkeypatch.setattr(runtime.ai, "_idx", 0)
        paused, resume = asyncio.Event(), asyncio.Event()

        async def slow_samples():
            paused.set()
            await resume.wait()
            return []

        monkeypatch.setattr(runtime, "_recent_reply_samples", slow_samples)
        interaction = InteractionContext(user_id=7, channel_id=44)
        interaction.privacy_epoch = deletion.write_epoch(7)
        message = NS(
            id=603,
            author=NS(id=7, display_name="Seven", mention="<@7>"),
            channel=NS(id=44, send=AsyncMock()),
            guild=NS(id=30),
            reply=AsyncMock(),
        )
        prepared = NS(
            user_id=7, channel_id=44, user={"mood": 0}, content="I prefer a better bot",
            romance=True,
        )
        task = asyncio.create_task(runtime._handle_special_trigger(message, interaction, prepared))
        await asyncio.wait_for(paused.wait(), 5)
        assert (await deletion.run(7)).complete
        resume.set()
        await asyncio.wait_for(task, 5)

        assert ai_calls == []
        message.reply.assert_not_awaited()
        assert _rows_about((memory.db_path, memory.shared_db_path), 7) == {}

    asyncio.run(check())


def test_voice_remember_never_writes_spoken_line_after_completed_deletion(monkeypatch, tmp_path):
    """Audit gap: VoiceConversation.remember called privacy.writes(uid) without the answer's epoch and did not
    recheck after awaiting is_pending(uid), so a deletion completing during remember/is_pending could still save
    [voice spoken] memory afterwards."""
    from privacy_deletion import PrivacyDeletionCoordinator

    async def check():
        service, ctx, _ = _started_voice(monkeypatch)
        memory = _memory(tmp_path)
        await memory.init()
        await memory.upsert_user(2, "pearl", "Pearl")
        deletion = PrivacyDeletionCoordinator(memory.db_path, {
            "memory_local": memory.reset_user_local,
            "memory_shared": memory.reset_user_shared,
            "voice_call_transcript": service.forget_call_lines,
        })
        deletion.settle_seconds = 0.05
        service.privacy = deletion
        try:
            await service.command(ctx, "start")
            service.mem = memory
            session = service.sessions[5]
            session.participants.add(2)

            add_spy = AsyncMock(wraps=memory.add_message)
            memory.add_message = add_spy
            in_pending, release_pending = asyncio.Event(), asyncio.Event()
            real_is_pending = deletion.is_pending

            async def slow_is_pending(uid):
                res = await real_is_pending(uid)
                in_pending.set()
                await release_pending.wait()
                return res

            deletion.is_pending = slow_is_pending
            task = asyncio.create_task(session.remember(2, "Your Tuesday appointment is noted."))
            await asyncio.wait_for(in_pending.wait(), 5)
            await deletion.run(2)
            release_pending.set()
            await asyncio.wait_for(task, 5)
            await _until_finished(deletion, 2)
            add_spy.assert_not_awaited()
            assert _rows_about((memory.db_path, memory.shared_db_path), 2) == {}
        finally:
            await service.close()
            await service.bot.close()

    asyncio.run(check())


# ── Supervisor review of round-3 fixes ───────────────────────────────────────
def test_forget_lines_purges_transcript_snapshots_of_deleted_speech(monkeypatch, tmp_path):
    """Review #1: forget_lines / forget_speaker must purge _transcript_snapshots so deleted words never remain
    in RAM (neither as keys nor in answering tuples)."""
    from privacy_deletion import PrivacyDeletionCoordinator

    async def check():
        service, ctx, _ = _started_voice(monkeypatch)
        memory = _memory(tmp_path)
        await memory.init()
        deletion = PrivacyDeletionCoordinator(memory.db_path, {
            "voice_call_transcript": service.forget_call_lines,
        })
        service.privacy = deletion
        try:
            await service.command(ctx, "start")
            session = service.sessions[5]
            session.participants.update({1, 2})
            session.name_of = lambda uid: {1: "Kit", 2: "Pearl"}.get(uid, "Someone")
            session.note_line(2, "My secret appointment is on Tuesday.")
            session.note_line(1, "Did Pearl say anything?")
            # Snapshot where Pearl is a contributor and snapshot where Pearl is the answering speaker.
            t1, _ = session.call_transcript_snapshot(answering=(1, "Did Pearl say anything?"))
            t2, _ = session.call_transcript_snapshot(answering=(2, "My secret appointment is on Tuesday."))
            assert "appointment" in t1 and t2
            assert session._transcript_snapshots

            assert (await deletion.run(2)).complete
            for key, (contributors, answering) in session._transcript_snapshots.items():
                assert "appointment" not in key
                assert 2 not in contributors
                if answering:
                    assert answering[0] != 2
                    assert "appointment" not in (answering[1] or "")
        finally:
            await service.close()
            await service.bot.close()

    asyncio.run(check())


def test_make_reply_rebuilds_stale_transcript_after_snapshot_miss_during_upsert_user(monkeypatch, tmp_path):
    """Review #1: when Pearl's deletion completes while make_reply awaits upsert_user (purging or evicting the
    snapshot), make_reply must rebuild from the current call log and never pass the stale transcript unguarded,
    and must fail closed if the session stopped or the speaker left."""
    from privacy_deletion import PrivacyDeletionCoordinator

    async def check():
        service, ctx, _ = _started_voice(monkeypatch)
        memory = _memory(tmp_path)
        await memory.init()
        await memory.upsert_user(1, "kit", "Kit")
        await memory.upsert_user(2, "pearl", "Pearl")
        service.mem = memory
        deletion = PrivacyDeletionCoordinator(memory.db_path, {
            "memory_local": memory.reset_user_local,
            "voice_call_transcript": service.forget_call_lines,
        })
        deletion.settle_seconds = 0.05
        service.privacy = deletion
        received = []

        async def fake_respond(*args, **kwargs):
            received.append(kwargs)
            return "Fine."

        service.respond = fake_respond
        try:
            await service.command(ctx, "start")
            session = service.sessions[5]
            session.participants.update({1, 2})
            session.name_of = lambda uid: {1: "Kit", 2: "Pearl"}.get(uid, "Someone")
            ctx.guild.get_member = lambda uid: NS(
                id=uid, display_name={1: "Kit", 2: "Pearl"}.get(uid, "Someone"),
                mention=f"<@{uid}>", __str__=lambda self: "member",
            )
            session.note_line(2, "My secret appointment is on Tuesday.")
            session.note_line(1, "Scara, what did Pearl just say?")
            transcript, _ = session.call_transcript_snapshot(answering=(1, "Scara, what did Pearl just say?"))
            extra = "Voice conversation: spoken dialogue only. "

            in_upsert, release_upsert = asyncio.Event(), asyncio.Event()
            real_upsert = memory.upsert_user

            async def paused_upsert(uid, *args, **kwargs):
                if uid == 1:
                    in_upsert.set()
                    await release_upsert.wait()
                return await real_upsert(uid, *args, **kwargs)

            memory.upsert_user = paused_upsert

            # Case 1: Pearl's deletion completes while make_reply awaits upsert_user and snapshot is absent/purged.
            task = asyncio.create_task(session.respond(1, "Scara, what did Pearl just say?", extra, transcript=transcript, voice_length="short"))
            await asyncio.wait_for(in_upsert.wait(), 5)
            assert (await deletion.run(2)).complete
            session._transcript_snapshots.clear()  # also simulates eviction/purge
            release_upsert.set()
            await asyncio.wait_for(task, 5)
            assert len(received) == 1
            assert "appointment" not in received[0]["voice_call"]["transcript"]
            assert "transcript_guard" in received[0]

            # Case 2: session stops while make_reply awaits upsert_user -> fail closed, generator never called.
            received.clear()
            in_upsert.clear()
            release_upsert.clear()
            task2 = asyncio.create_task(session.respond(1, "Scara, what did Pearl just say?", extra, transcript=transcript, voice_length="short"))
            await asyncio.wait_for(in_upsert.wait(), 5)
            session.active = False
            release_upsert.set()
            reply = await asyncio.wait_for(task2, 5)
            assert reply == ""
            assert received == []
        finally:
            await service.close()
            await service.bot.close()

    asyncio.run(check())


def test_privacy_callbacks_are_never_silently_dropped_by_wrappers(tmp_path):
    """Review #2: production code must not use _accepts_kwarg to silently drop still=/privacy_epoch= when
    signature introspection fails or a wrapper hides the parameter."""
    import grounded_search

    assert not hasattr(session_module, "_accepts_kwarg")
    assert not hasattr(grounded_search, "_accepts_kwarg")

    async def check():
        grounded_search.clear_search_caches()

        # Wrapper whose inspect.signature raises ValueError (like C/builtin/opaque callables).
        class OpaqueSTT:
            def __init__(self):
                self.seen_still = []

            async def __call__(self, pcm, *, still=None):
                self.seen_still.append(still)
                return ""

            @property
            def __signature__(self):
                raise ValueError("no signature")

        stt_fn = OpaqueSTT()
        s = make_session(stt=NS(transcribe=stt_fn))
        s.active = True
        now = time.monotonic()
        s.enqueue(Utterance(1, b"hello", now - 0.3, now))
        worker = asyncio.create_task(s.transcribe_loop())
        try:
            for _ in range(50):
                if stt_fn.seen_still:
                    break
                await asyncio.sleep(0.02)
            assert len(stt_fn.seen_still) == 1 and callable(stt_fn.seen_still[0])
        finally:
            await _stop(s, worker)

        # Same for search provider wrapped so signature introspection fails.
        class OpaqueSearch:
            def __init__(self):
                self.seen_still = []

            async def __call__(self, query, limit, *, still=None):
                self.seen_still.append(still)
                return []

            @property
            def __signature__(self):
                raise ValueError("no signature")

        search_fn = OpaqueSearch()
        provider = NS(name="opaque", search=search_fn)
        sentinel = lambda: True
        await grounded_search.search_with_fallback("kyoto weather", providers=[provider], still=sentinel)
        assert search_fn.seen_still == [sentinel]

    asyncio.run(check())


def test_restored_slash_calls_delivered_once_and_does_not_retry_on_internal_type_error(monkeypatch):
    """Review #3: RestoredSlash.invoke must call self.delivered once with privacy_epoch=epoch and must not
    catch an internal TypeError and call self.delivered a second time."""
    from discord.ext import commands
    from privacy_deletion import PrivacyDeletionCoordinator
    from restored_slash import RestoredSlash

    async def check():
        deletion = PrivacyDeletionCoordinator(":memory:", {})
        delivered_calls = []

        async def buggy_delivered(uid, answer, privacy_epoch=None):
            delivered_calls.append((uid, answer, privacy_epoch))
            raise TypeError("internal error after write")

        sent = AsyncMock()
        monkeypatch.setattr(commands.Context, "from_interaction", AsyncMock(return_value=NS(send=sent)))
        slash = RestoredSlash(
            bot=NS(),
            mem=NS(is_muted=AsyncMock(return_value=False)),
            privacy=deletion,
            secret=lambda text: False,
            archive=None,
            setup=AsyncMock(return_value={"mood": 0}),
            respond=AsyncMock(return_value="Fine."),
            delivered=buggy_delivered,
        )
        interaction = NS(
            user=NS(id=7, bot=False, display_name="Seven", mention="<@7>"),
            channel=NS(permissions_for=lambda u: NS(view_channel=True)),
            channel_id=44,
            guild=None,
            guild_id=None,
            response=NS(defer=AsyncMock()),
            followup=NS(send=AsyncMock()),
        )
        epoch = deletion.write_epoch(7)
        await slash.invoke(interaction, "scaramouche", "hello")
        assert delivered_calls == [(7, "Fine.", epoch)]

    asyncio.run(check())


# ── ASTRA's round-4 review of 8e03583 ────────────────────────────────────────
def test_answer_generated_from_deleted_contributors_words_is_discarded(runtime, monkeypatch, tmp_path):
    """ASTRA (8e03583) #1: if Pearl's deletion completes while Kit's reply is generating from Pearl's words,
    the returned answer must not be synthesized, played, noted in call_log, saved via remember, or emitted to
    bot_spoken; when no contributor changed, the answer is spoken and saved as before."""
    import threading
    from privacy_deletion import PrivacyDeletionCoordinator

    async def check():
        memory = _memory(tmp_path)
        await memory.init()
        await memory.upsert_user(1, "kit", "Kit")
        await memory.upsert_user(2, "pearl", "Pearl")
        service, ctx, _ = _started_voice(monkeypatch)
        service.mem = memory
        service.respond = runtime.get_response
        deletion = PrivacyDeletionCoordinator(memory.db_path, {
            "memory_local": memory.reset_user_local,
            "memory_shared": memory.reset_user_shared,
            "voice_call_transcript": service.forget_call_lines,
        })
        deletion.settle_seconds = 0.05
        service.privacy = deletion
        monkeypatch.setattr(runtime, "mem", memory)
        monkeypatch.setattr(runtime, "PRIVACY_DELETION", deletion)
        monkeypatch.setattr(runtime, "_learn_user_state", AsyncMock())
        monkeypatch.setattr(runtime, "_self_model_policy", lambda: NS(observe=AsyncMock()))
        monkeypatch.setattr(runtime, "_load_response_context", _fast_load_context(runtime))

        loop = asyncio.get_running_loop()
        in_ai = asyncio.Event()
        release_ai = threading.Event()
        pause_ai = [True]
        seen_prompts = []

        def fake_create(**kwargs):
            seen_prompts.append(kwargs["messages"])
            if pause_ai[0]:
                loop.call_soon_threadsafe(in_ai.set)
                release_ai.wait(timeout=5)
            return NS(choices=[NS(message=NS(content="Pearl's appointment is Tuesday."))])

        monkeypatch.setattr(runtime.ai, "_clients", [NS(chat=NS(completions=NS(create=fake_create)))])
        monkeypatch.setattr(runtime.ai, "_idx", 0)

        try:
            await service.command(ctx, "start")
            session = service.sessions[5]
            session.participants.update({1, 2})
            session.name_of = lambda uid: {1: "Kit", 2: "Pearl"}.get(uid, "Someone")
            ctx.guild.get_member = lambda uid: NS(
                id=uid, display_name={1: "Kit", 2: "Pearl"}.get(uid, "Someone"),
                mention=f"<@{uid}>", __str__=lambda self: "member",
            )
            play_spy = AsyncMock(return_value=True)
            synth_spy = AsyncMock(return_value=b"audio")
            real_remember = session.remember
            remember_spy = AsyncMock(wraps=real_remember)
            feature_spy = AsyncMock(return_value={})
            session.playback = NS(play=play_spy, stop=AsyncMock(), vc=NS(is_playing=lambda: False), source=None)
            session.synthesize = synth_spy
            session.remember = remember_spy
            session.feature_router = NS(handle_event=feature_spy, permit=AsyncMock(return_value=True), revoke=Mock())

            # Repro: Kit asks what Pearl said; Pearl's deletion completes while AI is running.
            session.note_line(2, "My appointment is Tuesday.")
            session.note_line(1, "Scara, what did Pearl say?")
            task = asyncio.create_task(
                session.answer(1, "Scara, what did Pearl say?", session.generation, session.epochs[1])
            )
            await asyncio.wait_for(in_ai.wait(), 5)
            assert any("appointment" in m["content"] for m in seen_prompts[0])
            assert (await deletion.run(2)).complete
            release_ai.set()
            await asyncio.wait_for(task, 5)
            if session.providers:
                await asyncio.gather(*list(session.providers), return_exceptions=True)

            synth_spy.assert_not_awaited()
            play_spy.assert_not_awaited()
            remember_spy.assert_not_awaited()
            feature_spy.assert_not_awaited()
            assert all("appointment" not in line for _, _, line in session.call_log)
            kit_msgs = await memory.get_history(1, 10, limit=20)
            assert all("appointment" not in m["content"] for m in kit_msgs)

            # Control: when no contributor changed, the answer is spoken, noted, remembered and sent to features.
            pause_ai[0] = False
            seen_prompts.clear()
            await memory.upsert_user(2, "pearl", "Pearl")
            session.note_line(2, "My concert is Friday.")
            session.note_line(1, "Scara, what did Pearl say about Friday?")
            await asyncio.wait_for(
                session.answer(1, "Scara, what did Pearl say about Friday?", session.generation, session.epochs[1]),
                5,
            )
            synth_spy.assert_awaited()
            play_spy.assert_awaited()
            remember_spy.assert_awaited()
            assert any(
                call.args[0].kind == "bot_spoken" for call in feature_spy.await_args_list
            )
            assert any(uid is None and "Tuesday" in line for _, uid, line in session.call_log)
            kit_msgs = await memory.get_history(1, 10, limit=20)
            assert any("[voice spoken]" in m["content"] for m in kit_msgs)
        finally:
            release_ai.set()
            await service.close()
            await service.bot.close()

    asyncio.run(check())


def _fast_load_context(runtime):
    async def load(request, user, interaction):
        ctx_obj = runtime._minimal_response_context(request, user, interaction)
        ctx_obj.channel_prompt = await runtime._channel_context_for(request)
        runtime._assemble_response_prompt(ctx_obj)
        return ctx_obj

    return load


def test_rebuilt_transcript_checks_final_contributors_not_removed_ones(runtime, monkeypatch, tmp_path):
    """ASTRA (8e03583) #1: when the generator rebuilds a transcript removing Pearl and keeping Alex, Pearl's
    earlier deletion must not discard the clean answer, while Alex deleting during generation/TTS must."""
    import threading
    from privacy_deletion import PrivacyDeletionCoordinator

    async def check():
        memory = _memory(tmp_path)
        await memory.init()
        for uid, uname, dname in ((1, "kit", "Kit"), (2, "pearl", "Pearl"), (3, "alex", "Alex")):
            await memory.upsert_user(uid, uname, dname)
        service, ctx, _ = _started_voice(monkeypatch)
        service.mem = memory
        service.respond = runtime.get_response
        deletion = PrivacyDeletionCoordinator(memory.db_path, {
            "memory_local": memory.reset_user_local,
            "memory_shared": memory.reset_user_shared,
            "voice_call_transcript": service.forget_call_lines,
        })
        deletion.settle_seconds = 0.05
        service.privacy = deletion
        monkeypatch.setattr(runtime, "mem", memory)
        monkeypatch.setattr(runtime, "PRIVACY_DELETION", deletion)
        monkeypatch.setattr(runtime, "_learn_user_state", AsyncMock())
        monkeypatch.setattr(runtime, "_self_model_policy", lambda: NS(observe=AsyncMock()))

        in_load, release_load = asyncio.Event(), asyncio.Event()
        fast_load = _fast_load_context(runtime)

        async def paused_load(request, user, interaction):
            in_load.set()
            await release_load.wait()
            return await fast_load(request, user, interaction)

        monkeypatch.setattr(runtime, "_load_response_context", paused_load)

        loop = asyncio.get_running_loop()
        in_ai = asyncio.Event()
        release_ai = threading.Event()
        pause_ai = [False]
        ai_prompts = []

        def fake_create(**kwargs):
            ai_prompts.append(kwargs["messages"])
            if pause_ai[0]:
                loop.call_soon_threadsafe(in_ai.set)
                release_ai.wait(timeout=5)
            return NS(choices=[NS(message=NS(content="Alex mentioned the concert."))])

        monkeypatch.setattr(runtime.ai, "_clients", [NS(chat=NS(completions=NS(create=fake_create)))])
        monkeypatch.setattr(runtime.ai, "_idx", 0)

        try:
            await service.command(ctx, "start")
            session = service.sessions[5]
            session.participants.update({1, 2, 3})
            session.name_of = lambda uid: {1: "Kit", 2: "Pearl", 3: "Alex"}.get(uid, "Someone")
            ctx.guild.get_member = lambda uid: NS(
                id=uid, display_name={1: "Kit", 2: "Pearl", 3: "Alex"}.get(uid, "Someone"),
                mention=f"<@{uid}>", __str__=lambda self: "member",
            )
            play_spy = AsyncMock(return_value=True)
            synth_spy = AsyncMock(return_value=b"audio")
            remember_spy = AsyncMock(wraps=session.remember)
            session.playback = NS(play=play_spy, stop=AsyncMock(), vc=NS(is_playing=lambda: False), source=None)
            session.synthesize = synth_spy
            session.remember = remember_spy

            # Case 1: Pearl deleted during context load -> generator rebuilds keeping only Alex -> clean answer spoken!
            session.note_line(2, "Pearl secret.")
            session.note_line(3, "Alex likes concerts.")
            session.note_line(1, "Scara, what is everyone talking about?")
            t1 = asyncio.create_task(
                session.answer(1, "Scara, what is everyone talking about?", session.generation, session.epochs[1])
            )
            await asyncio.wait_for(in_load.wait(), 5)
            assert (await deletion.run(2)).complete
            release_load.set()
            await asyncio.wait_for(t1, 5)
            assert len(ai_prompts) == 1
            assert all("Pearl secret" not in m["content"] for m in ai_prompts[0])
            assert any("Alex likes concerts" in m["content"] for m in ai_prompts[0])
            synth_spy.assert_awaited()
            play_spy.assert_awaited()
            remember_spy.assert_awaited()

            # Case 2: Pearl deleted before generation (rebuilt with Alex), then Alex deleted DURING generation -> discarded!
            in_load.clear()
            release_load.clear()
            in_ai.clear()
            release_ai.clear()
            pause_ai[0] = True
            synth_spy.reset_mock()
            play_spy.reset_mock()
            remember_spy.reset_mock()
            await memory.upsert_user(2, "pearl", "Pearl")
            session.note_line(2, "Pearl secret two.")
            session.note_line(3, "Alex private dentist visit.")
            session.note_line(1, "Scara, summarize again?")
            t2 = asyncio.create_task(
                session.answer(1, "Scara, summarize again?", session.generation, session.epochs[1])
            )
            await asyncio.wait_for(in_load.wait(), 5)
            assert (await deletion.run(2)).complete
            release_load.set()
            await asyncio.wait_for(in_ai.wait(), 5)
            assert (await deletion.run(3)).complete
            release_ai.set()
            await asyncio.wait_for(t2, 5)
            synth_spy.assert_not_awaited()
            play_spy.assert_not_awaited()
            remember_spy.assert_not_awaited()
        finally:
            release_load.set()
            release_ai.set()
            await service.close()
            await service.bot.close()

    asyncio.run(check())


def test_contributor_deleted_during_tts_or_playback_stops_later_steps(monkeypatch, tmp_path):
    """ASTRA (8e03583) #1: if a contributor is deleted during TTS synthesis or during playback of the first
    piece, nothing further is played, noted, remembered, or sent to bot_spoken."""
    from privacy_deletion import PrivacyDeletionCoordinator

    async def check():
        memory = _memory(tmp_path)
        await memory.init()
        deletion = PrivacyDeletionCoordinator(memory.db_path, {})

        # Case 1: Pearl deleted while TTS synthesis is running -> never played, noted, or remembered.
        in_tts, release_tts = asyncio.Event(), asyncio.Event()

        async def slow_synth(uid, part, **kwargs):
            in_tts.set()
            await release_tts.wait()
            return b"audio"

        play_spy = AsyncMock(return_value=True)
        remember_spy = AsyncMock()
        feature_spy = AsyncMock(return_value={})
        s = make_session(
            playback=NS(play=play_spy, stop=AsyncMock(), vc=NS(is_playing=lambda: False), source=None),
            respond=AsyncMock(return_value="Pearl's appointment is Tuesday."),
            synthesize=slow_synth,
            remember=remember_spy,
            privacy_epoch=deletion.write_epoch,
            privacy=deletion,
        )
        s.feature_router = NS(handle_event=feature_spy, permit=AsyncMock(return_value=True), revoke=Mock())
        s.active = True
        s.participants.update({1, 2})
        s.note_line(2, "My appointment is Tuesday.")
        s.note_line(1, "What did Pearl say?")
        task = asyncio.create_task(s.answer(1, "What did Pearl say?", s.generation, s.epochs[1]))
        await asyncio.wait_for(in_tts.wait(), 5)
        assert (await deletion.run(2)).complete
        release_tts.set()
        await asyncio.wait_for(task, 5)
        play_spy.assert_not_awaited()
        remember_spy.assert_not_awaited()
        feature_spy.assert_not_awaited()
        assert all(uid is not None for _, uid, _ in s.call_log)

        # Case 2: Pearl deleted during playback of piece 0 -> not noted/remembered/bot_spoken, piece 1 never played.
        in_play, release_play = asyncio.Event(), asyncio.Event()
        played_count = [0]

        async def slow_play(audio):
            played_count[0] += 1
            if played_count[0] == 1:
                in_play.set()
                await release_play.wait()
            return True

        remember_spy2 = AsyncMock()
        feature_spy2 = AsyncMock(return_value={})
        two_pieces = (
            "Pearl's appointment is on Tuesday afternoon at the clinic downtown. "
            "She also mentioned bringing her records with her to the second floor office."
        )
        s2 = make_session(
            playback=NS(play=slow_play, stop=AsyncMock(), vc=NS(is_playing=lambda: False), source=None),
            respond=AsyncMock(return_value=two_pieces),
            synthesize=AsyncMock(return_value=b"audio"),
            remember=remember_spy2,
            privacy_epoch=deletion.write_epoch,
            privacy=deletion,
        )
        s2.feature_router = NS(handle_event=feature_spy2, permit=AsyncMock(return_value=True), revoke=Mock())
        s2.active = True
        s2.participants.update({1, 2})
        s2.note_line(2, "My appointment is Tuesday.")
        s2.note_line(1, "What did Pearl say?")
        task2 = asyncio.create_task(s2.answer(1, "What did Pearl say?", s2.generation, s2.epochs[1]))
        await asyncio.wait_for(in_play.wait(), 5)
        assert (await deletion.run(2)).complete
        release_play.set()
        await asyncio.wait_for(task2, 5)
        assert played_count[0] == 1
        remember_spy2.assert_not_awaited()
        feature_spy2.assert_not_awaited()
        assert all(uid is not None for _, uid, _ in s2.call_log)

    asyncio.run(check())


def test_speech_captured_during_deletion_and_queued_after_completion_is_dropped(monkeypatch, tmp_path):
    """ASTRA (8e03583) #2: 20 frames captured through receive_loop while deletion is running, with deletion
    finishing during the 600 ms silence gap before enqueue, must be dropped after STT and never enter
    call_log, feature_router, or respond."""
    from privacy_deletion import PrivacyDeletionCoordinator
    from voice_conversation.session import Session
    from voice_conversation.speech import Limits

    async def check():
        memory = _memory(tmp_path)
        await memory.init()
        after_forget, release_deletion = asyncio.Event(), asyncio.Event()

        async def pause_after_forget(uid):
            after_forget.set()
            await release_deletion.wait()

        backend = NS(
            frames=session_module.queue.Queue(maxsize=128),
            active=True,
            unhealthy=lambda: False,
            stop=AsyncMock(),
            metrics={},
        )
        stt_done = asyncio.Event()

        async def fake_stt(pcm, *, still=None):
            stt_done.set()
            return "My appointment is Tuesday."

        feature_spy = AsyncMock(return_value={})
        respond_spy = AsyncMock(return_value="Fine.")
        deletion = None

        async def forget_call(uid):
            s.forget_speaker(uid)

        deletion = PrivacyDeletionCoordinator(memory.db_path, {
            "voice_call_transcript": forget_call,
            "late_stage": pause_after_forget,
        })
        s = Session(
            channel_id=10,
            initiator=1,
            name="scaramouche",
            backend=backend,
            stt=NS(transcribe=fake_stt),
            playback=NS(play=AsyncMock(return_value=True), stop=AsyncMock(), vc=NS(is_playing=lambda: False)),
            respond=respond_spy,
            synthesize=AsyncMock(return_value=b"audio"),
            remember=AsyncMock(),
            notify=AsyncMock(),
            limits=Limits(),
            vad=NS(is_speech=lambda pcm, rate: True),
            privacy_epoch=deletion.write_epoch,
            deletion_pending=lambda uid: deletion.is_pending(uid),
            privacy=deletion,
        )
        s.feature_router = NS(handle_event=feature_spy, permit=AsyncMock(return_value=True), revoke=Mock())
        s.active = True
        s.participants.update({1, 2})
        rx = asyncio.create_task(s.receive_loop())
        tx = asyncio.create_task(s.transcribe_loop())
        try:
            wiping = asyncio.create_task(deletion.run(2))
            await asyncio.wait_for(after_forget.wait(), 5)
            assert deletion.deleting(2)

            # 20 voiced 20ms/48k/stereo PCM frames arrive while deletion is running.
            frame = b"\x01\x02" * 1920
            now = time.monotonic()
            for i in range(20):
                backend.frames.put_nowait((2, frame, now + i * 0.001))
            for _ in range(50):
                if 2 in s.segmenter.users and s.segmenter.users[2].speech_ms >= 400:
                    break
                await asyncio.sleep(0.02)
            assert 2 in s.segmenter.users and s.segmenter.users[2].speech_ms >= 400

            # Deletion finishes during the 600 ms silence gap before segmenter.expire() queues the utterance.
            release_deletion.set()
            assert (await asyncio.wait_for(wiping, 5)).complete
            assert not deletion.deleting(2) and not await deletion.is_pending(2)

            # Wait for the 600 ms silence gap to expire and transcribe_loop to finish processing.
            await asyncio.wait_for(stt_done.wait(), 5)
            await asyncio.sleep(0.15)

            assert "appointment" not in s.call_transcript()
            assert all("appointment" not in text for _, _, text in s.call_log)
            feature_spy.assert_not_awaited()
            respond_spy.assert_not_awaited()
        finally:
            release_deletion.set()
            s.active = False
            for task in (rx, tx):
                task.cancel()
            await asyncio.gather(rx, tx, return_exceptions=True)

    asyncio.run(check())


def test_spoken_leave_captured_during_deletion_and_queued_after_completion_still_leaves(tmp_path):
    """ASTRA (8e03583) #2: a spoken leave captured through receive_loop during a deletion and queued after
    the deletion completes during the silence window must still make him leave."""
    from privacy_deletion import PrivacyDeletionCoordinator
    from voice_conversation.session import Session
    from voice_conversation.speech import Limits

    async def check():
        memory = _memory(tmp_path)
        await memory.init()
        after_forget, release_deletion = asyncio.Event(), asyncio.Event()

        async def pause_after_forget(uid):
            after_forget.set()
            await release_deletion.wait()

        backend = NS(
            frames=session_module.queue.Queue(maxsize=128),
            active=True,
            unhealthy=lambda: False,
            stop=AsyncMock(),
            metrics={},
        )
        leave_spy = AsyncMock()
        feature_spy = AsyncMock(return_value={})

        async def forget_call(uid):
            s.forget_speaker(uid)

        deletion = PrivacyDeletionCoordinator(memory.db_path, {
            "voice_call_transcript": forget_call,
            "late_stage": pause_after_forget,
        })
        s = Session(
            channel_id=10,
            initiator=1,
            name="scaramouche",
            backend=backend,
            stt=NS(transcribe=AsyncMock(return_value="Scaramouche, leave the voice channel.")),
            playback=NS(play=AsyncMock(return_value=True), stop=AsyncMock(), vc=NS(is_playing=lambda: False)),
            respond=AsyncMock(return_value="Fine."),
            synthesize=AsyncMock(return_value=b"audio"),
            remember=AsyncMock(),
            notify=AsyncMock(),
            on_spoken_leave=leave_spy,
            limits=Limits(),
            vad=NS(is_speech=lambda pcm, rate: True),
            privacy_epoch=deletion.write_epoch,
            deletion_pending=lambda uid: deletion.is_pending(uid),
            privacy=deletion,
        )
        s.feature_router = NS(handle_event=feature_spy, permit=AsyncMock(return_value=True), revoke=Mock())
        s.active = True
        s.participants.update({1, 2})
        rx = asyncio.create_task(s.receive_loop())
        tx = asyncio.create_task(s.transcribe_loop())
        try:
            wiping = asyncio.create_task(deletion.run(2))
            await asyncio.wait_for(after_forget.wait(), 5)
            assert deletion.deleting(2)

            frame = b"\x01\x02" * 1920
            now = time.monotonic()
            for i in range(20):
                backend.frames.put_nowait((2, frame, now + i * 0.001))
            for _ in range(50):
                if 2 in s.segmenter.users and s.segmenter.users[2].speech_ms >= 400:
                    break
                await asyncio.sleep(0.02)

            release_deletion.set()
            assert (await asyncio.wait_for(wiping, 5)).complete

            for _ in range(100):
                if s.leave_requested:
                    break
                await asyncio.sleep(0.03)
            assert s.leave_requested
            leave_spy.assert_awaited_once_with(2)
            assert not s.call_log
            feature_spy.assert_not_awaited()
        finally:
            release_deletion.set()
            s.active = False
            for task in (rx, tx):
                task.cancel()
            await asyncio.gather(rx, tx, return_exceptions=True)

    asyncio.run(check())


def test_duo_autoplay_never_recreates_deleted_initiator_records_after_history_wait(runtime, monkeypatch, tmp_path):
    """ASTRA (8e03583) #3: if a duo interview's initiator completes deletion while _duo_autoplay_loop waits on
    channel.history, autoplay must post no reply and leave users, user_preferences, shared_users and messages empty."""
    import sqlite3
    from privacy_deletion import PrivacyDeletionCoordinator

    async def check():
        memory = _memory(tmp_path)
        await memory.init()
        await memory.upsert_user(7, "pearl", "Pearl")
        await memory.add_message(7, 44, "user", "My secret Tuesday clinic visit.")
        await memory.set_duo_session(
            44, "interview", "secret Tuesday clinic visit", runtime.PARTNER_NAME,
            initiator_user_id=7, awaiting_bot=runtime.BOT_NAME, autoplay_turns=2, autoplay_delay=2,
        )
        # Backdate next_autoplay_ts so the duo session is due immediately.
        with sqlite3.connect(memory.shared_db_path) as db:
            db.execute("UPDATE duo_sessions SET next_autoplay_ts=? WHERE channel_id=44", (time.time() - 10,))
            db.commit()

        deletion = PrivacyDeletionCoordinator(memory.db_path, {
            "memory_local": memory.reset_user_local,
            "memory_shared": memory.reset_user_shared,
        })
        monkeypatch.setattr(runtime, "mem", memory)
        monkeypatch.setattr(runtime, "PRIVACY_DELETION", deletion)
        monkeypatch.setattr(runtime, "_learn_user_state", AsyncMock())
        monkeypatch.setattr(runtime, "_self_model_policy", lambda: NS(observe=AsyncMock()))
        monkeypatch.setattr(runtime, "_load_response_context", _fast_load_context(runtime))

        ai_prompts = []

        def fake_create(**kwargs):
            ai_prompts.append(kwargs["messages"])
            return NS(choices=[NS(message=NS(content="Tell me more about Tuesday."))])

        monkeypatch.setattr(runtime.ai, "_clients", [NS(chat=NS(completions=NS(create=fake_create)))])
        monkeypatch.setattr(runtime.ai, "_idx", 0)

        in_history, release_history = asyncio.Event(), asyncio.Event()
        candidate = NS(
            author=NS(id=7, bot=False, name="pearl", display_name="Pearl", mention="<@7>"),
            content="It is at noon.",
        )

        async def history(limit=8):
            in_history.set()
            await release_history.wait()
            yield candidate

        channel = NS(id=44, guild=NS(id=30), history=history, send=AsyncMock())
        scans = [0]

        async def fake_sleep(delay):
            if delay == 8:
                scans[0] += 1

        monkeypatch.setattr(runtime.bot, "wait_until_ready", AsyncMock())
        monkeypatch.setattr(runtime.bot, "is_closed", lambda: scans[0] >= 1)
        monkeypatch.setattr(runtime.bot, "get_channel", lambda cid: channel if cid == 44 else None)
        monkeypatch.setattr(runtime.asyncio, "sleep", fake_sleep)

        loop_task = asyncio.create_task(runtime._duo_autoplay_loop())
        await asyncio.wait_for(in_history.wait(), 5)
        assert (await deletion.run(7)).complete
        assert await memory.get_duo_session(44) is None
        assert _rows_about((memory.db_path, memory.shared_db_path), 7) == {}

        release_history.set()
        await asyncio.wait_for(loop_task, 5)
        await _until_finished(deletion, 7)

        channel.send.assert_not_awaited()
        assert ai_prompts == []
        assert await memory.get_duo_session(44) is None
        assert _rows_about((memory.db_path, memory.shared_db_path), 7) == {}

    asyncio.run(check())


def test_duo_autoplay_control_replies_and_saves_without_deletion(runtime, monkeypatch, tmp_path):
    """ASTRA (8e03583) #3 control: without a deletion, duo autoplay still posts a reply and saves as before."""
    import sqlite3
    from privacy_deletion import PrivacyDeletionCoordinator

    async def check():
        memory = _memory(tmp_path)
        await memory.init()
        await memory.upsert_user(7, "pearl", "Pearl")
        await memory.set_duo_session(
            44, "interview", "favorite music", runtime.PARTNER_NAME,
            initiator_user_id=7, awaiting_bot=runtime.BOT_NAME, autoplay_turns=2, autoplay_delay=2,
        )
        with sqlite3.connect(memory.shared_db_path) as db:
            db.execute("UPDATE duo_sessions SET next_autoplay_ts=? WHERE channel_id=44", (time.time() - 10,))
            db.commit()

        deletion = PrivacyDeletionCoordinator(memory.db_path, {
            "memory_local": memory.reset_user_local,
            "memory_shared": memory.reset_user_shared,
        })
        monkeypatch.setattr(runtime, "mem", memory)
        monkeypatch.setattr(runtime, "PRIVACY_DELETION", deletion)
        monkeypatch.setattr(runtime, "_learn_user_state", AsyncMock())
        monkeypatch.setattr(runtime, "_self_model_policy", lambda: NS(observe=AsyncMock()))
        monkeypatch.setattr(runtime, "_load_response_context", _fast_load_context(runtime))
        monkeypatch.setattr(
            runtime.ai, "_clients",
            [NS(chat=NS(completions=NS(create=lambda **kw: NS(choices=[NS(message=NS(content="Adequate taste."))]))))],
        )
        monkeypatch.setattr(runtime.ai, "_idx", 0)

        candidate = NS(
            author=NS(id=7, bot=False, name="pearl", display_name="Pearl", mention="<@7>"),
            content="I like synth pop.",
        )

        async def history(limit=8):
            yield candidate

        channel = NS(id=44, guild=NS(id=30), history=history, send=AsyncMock())
        scans = [0]

        async def fake_sleep(delay):
            if delay == 8:
                scans[0] += 1

        monkeypatch.setattr(runtime.bot, "wait_until_ready", AsyncMock())
        monkeypatch.setattr(runtime.bot, "is_closed", lambda: scans[0] >= 1)
        monkeypatch.setattr(runtime.bot, "get_channel", lambda cid: channel if cid == 44 else None)
        monkeypatch.setattr(runtime.asyncio, "sleep", fake_sleep)

        await asyncio.wait_for(runtime._duo_autoplay_loop(), 5)
        channel.send.assert_awaited_once()
        msgs = await memory.get_history(7, 44, limit=10)
        assert any(m["role"] == "assistant" and "Adequate taste" in m["content"] for m in msgs)
        updated = await memory.get_duo_session(44)
        assert updated is not None and updated["autoplay_remaining"] == 1

    asyncio.run(check())


def test_topic_forget_during_voice_reply_blocks_ai_and_sqlite_writes(runtime, monkeypatch, tmp_path):
    """ASTRA (8e03583) #4: running forget_call_lines (used by !forget <topic>, bumping session speaker epoch
    but not privacy write epoch) while response-context loading is paused must prevent the forgotten line
    from reaching the AI or being inserted into SQLite."""
    from privacy_deletion import PrivacyDeletionCoordinator

    async def check():
        memory = _memory(tmp_path)
        await memory.init()
        await memory.upsert_user(1, "kit", "Kit")
        service, ctx, _ = _started_voice(monkeypatch)
        service.mem = memory
        service.respond = runtime.get_response
        deletion = PrivacyDeletionCoordinator(memory.db_path, {
            "memory_local": memory.reset_user_local,
            "memory_shared": memory.reset_user_shared,
            "voice_call_transcript": service.forget_call_lines,
        })
        service.privacy = deletion
        monkeypatch.setattr(runtime, "mem", memory)
        monkeypatch.setattr(runtime, "PRIVACY_DELETION", deletion)
        monkeypatch.setattr(runtime, "_learn_user_state", AsyncMock())
        monkeypatch.setattr(runtime, "_self_model_policy", lambda: NS(observe=AsyncMock()))

        ai_prompts = []

        def fake_create(**kwargs):
            ai_prompts.append(kwargs["messages"])
            return NS(choices=[NS(message=NS(content="Noted."))])

        monkeypatch.setattr(runtime.ai, "_clients", [NS(chat=NS(completions=NS(create=fake_create)))])
        monkeypatch.setattr(runtime.ai, "_idx", 0)

        in_load, release_load = asyncio.Event(), asyncio.Event()
        fast_load = _fast_load_context(runtime)

        async def paused_load(request, user, interaction):
            in_load.set()
            await release_load.wait()
            return await fast_load(request, user, interaction)

        monkeypatch.setattr(runtime, "_load_response_context", paused_load)

        try:
            await service.command(ctx, "start")
            session = service.sessions[5]
            session.participants.add(1)
            ctx.guild.get_member = lambda uid: NS(
                id=uid, display_name="Kit", mention="<@1>", __str__=lambda self: "kit",
            )
            play_spy = AsyncMock(return_value=True)
            session.playback = NS(play=play_spy, stop=AsyncMock(), vc=NS(is_playing=lambda: False), source=None)
            session.synthesize = AsyncMock(return_value=b"audio")

            p_epoch_before = deletion.write_epoch(1)
            spk_epoch_before = session.epochs[1]
            session.note_line(1, "Scara, my appointment is Tuesday")
            session.current_user = 1
            session.response_task = asyncio.create_task(
                session.answer(1, "Scara, my appointment is Tuesday", session.generation, session.epochs[1])
            )
            await asyncio.wait_for(in_load.wait(), 5)

            # Exact call-line cleanup used by !forget <topic>: bumps speaker epoch, NOT privacy write epoch.
            await service.forget_call_lines(1)
            assert session.epochs[1] > spk_epoch_before
            assert deletion.write_epoch(1) == p_epoch_before

            release_load.set()
            await asyncio.gather(session.response_task, return_exceptions=True)
            if session.providers:
                await asyncio.gather(*list(session.providers), return_exceptions=True)

            assert ai_prompts == []
            play_spy.assert_not_awaited()
            rows = _rows_about((memory.db_path, memory.shared_db_path), 1)
            assert "messages" not in rows
            assert "memory_bank" not in rows
        finally:
            release_load.set()
            await service.close()
            await service.bot.close()

    asyncio.run(check())


def test_transcript_snapshots_never_retain_spoken_text_and_expire_on_prune_and_reply_finish(monkeypatch, tmp_path):
    """ASTRA (8e03583) #5: _transcript_snapshots must never store spoken text in keys or values, must drop
    expired entries when prune_call_log runs (601 s later), and must drop a reply's entry when it finishes."""
    from privacy_deletion import PrivacyDeletionCoordinator

    def _contains_text(obj, needle):
        if isinstance(obj, str):
            return needle.lower() in obj.lower()
        if isinstance(obj, dict):
            return any(_contains_text(k, needle) or _contains_text(v, needle) for k, v in obj.items())
        if isinstance(obj, (list, tuple, set, frozenset)):
            return any(_contains_text(item, needle) for item in obj)
        return False

    async def check():
        clock = [1000.0]
        monkeypatch.setattr(session_module.time, "monotonic", lambda: clock[0])
        service, ctx, _ = _started_voice(monkeypatch)
        memory = _memory(tmp_path)
        await memory.init()
        await memory.upsert_user(1, "kit", "Kit")
        await memory.upsert_user(2, "pearl", "Pearl")
        service.mem = memory
        service.privacy = PrivacyDeletionCoordinator(memory.db_path, {})
        service.respond = AsyncMock(return_value="Fine.")
        try:
            await service.command(ctx, "start")
            session = service.sessions[5]
            session.participants.update({1, 2})
            session.name_of = lambda uid: {1: "Kit", 2: "Pearl"}.get(uid, "Someone")
            ctx.guild.get_member = lambda uid: NS(
                id=uid, display_name={1: "Kit", 2: "Pearl"}.get(uid, "Someone"),
                mention=f"<@{uid}>", __str__=lambda self: "member",
            )
            session.playback = NS(play=AsyncMock(return_value=True), stop=AsyncMock(),
                                  vc=NS(is_playing=lambda: False), source=None)
            session.synthesize = AsyncMock(return_value=b"audio")

            # 1) Snapshot metadata never contains spoken words, and expires on prune after 601 s.
            session.note_line(2, "Pearl's clinic appointment is on Tuesday.")
            session.note_line(1, "Kit lives on Willow Street.")
            transcript, _ = session.call_transcript_snapshot(answering=(1, "Kit lives on Willow Street."))
            assert "clinic appointment" in transcript
            assert session._transcript_snapshots
            assert not _contains_text(session._transcript_snapshots, "clinic")
            assert not _contains_text(session._transcript_snapshots, "appointment")
            assert not _contains_text(session._transcript_snapshots, "Willow")

            clock[0] += 601.0
            session.prune_call_log()
            assert not session.call_log
            assert not session._transcript_snapshots

            # 2) After a full reply finishes, its snapshot entry is dropped too.
            session.note_line(2, "Pearl's second secret is Wednesday.")
            session.note_line(1, "Scara, what did she say?")
            await session.answer(1, "Scara, what did she say?", session.generation, session.epochs[1])
            assert not session._transcript_snapshots
            assert not _contains_text(session._transcript_snapshots, "Wednesday")
        finally:
            await service.close()
            await service.bot.close()

    asyncio.run(check())


# ── Follow-up audit around the round-4 fixes ─────────────────────────────────
def test_normal_dm_delivery_skips_home_roommate_side_effect_after_deletion(runtime, monkeypatch, tmp_path):
    """Audit gap: _deliver_normal_reply forwarded the reply text to HOME.roommate even after the user's
    deletion had completed."""
    from interaction_policy import classify
    from privacy_deletion import PrivacyDeletionCoordinator
    from test_message_pipeline import fake_message, prepared

    async def check():
        memory = _memory(tmp_path)
        await memory.init()
        await memory.upsert_user(7, "seven", "Seven")
        deletion = PrivacyDeletionCoordinator(memory.db_path, {
            "memory_local": memory.reset_user_local,
            "memory_shared": memory.reset_user_shared,
        })
        monkeypatch.setattr(runtime, "mem", memory)
        monkeypatch.setattr(runtime, "PRIVACY_DELETION", deletion)
        monkeypatch.setattr(runtime, "FISH_AUDIO_API_KEY", "")
        monkeypatch.setattr(runtime, "maybe_react", AsyncMock())
        monkeypatch.setattr(runtime.troll, "after_reply", AsyncMock())
        home_spy = AsyncMock()
        monkeypatch.setattr(runtime.HOME, "client", NS(enabled=True))
        monkeypatch.setattr(runtime.HOME, "roommate", home_spy)

        message = fake_message(runtime, guild=False, content="Remember my clinic appointment Tuesday.")
        item = prepared(content=message.content)
        item.is_dm = True
        interaction = classify(item.content, user_id=7, channel_id=7, guild_id=None)
        interaction.privacy_epoch = deletion.write_epoch(7)
        assert (await deletion.run(7)).complete

        await runtime._deliver_normal_reply(
            message, interaction, item, "Your Tuesday clinic appointment is noted."
        )
        home_spy.assert_not_awaited()
        runtime.troll.after_reply.assert_not_awaited()
        assert _rows_about((memory.db_path, memory.shared_db_path), 7) == {}

    asyncio.run(check())


def test_tedtalk_followup_skips_reply_and_writes_when_deleted_during_generation(runtime, monkeypatch, tmp_path):
    """Audit gap: _handle_tedtalk_followup started before deletion must not post its reply or insert
    user/assistant rows into SQLite if deletion completes while generation is running."""
    import threading
    from interaction_policy import classify
    from privacy_deletion import PrivacyDeletionCoordinator
    from test_message_pipeline import fake_message, prepared

    async def check():
        memory = _memory(tmp_path)
        await memory.init()
        await memory.upsert_user(7, "seven", "Seven")
        deletion = PrivacyDeletionCoordinator(memory.db_path, {
            "memory_local": memory.reset_user_local,
            "memory_shared": memory.reset_user_shared,
        })
        monkeypatch.setattr(runtime, "mem", memory)
        monkeypatch.setattr(runtime, "PRIVACY_DELETION", deletion)
        monkeypatch.setitem(runtime._tedtalk_cache, 7, {
            "channel_id": 20, "ts": time.time(), "material": "Lecture notes on Tuesday surgery.",
        })

        loop = asyncio.get_running_loop()
        in_ai = asyncio.Event()
        release_ai = threading.Event()

        def fake_create(**kwargs):
            loop.call_soon_threadsafe(in_ai.set)
            release_ai.wait(timeout=5)
            return NS(choices=[NS(message=NS(content="Regarding your Tuesday surgery question..."))])

        monkeypatch.setattr(runtime.ai, "_clients", [NS(chat=NS(completions=NS(create=fake_create)))])
        monkeypatch.setattr(runtime.ai, "_idx", 0)

        ref = NS(author=NS(id=runtime.bot.user.id if runtime.bot.user else 999))
        monkeypatch.setattr(runtime.bot, "_connection", NS(user=NS(id=ref.author.id)))
        message = fake_message(runtime, content="Can you clarify what you meant about Tuesday?")
        item = prepared(content=message.content)
        item.reference_message = ref
        interaction = classify(item.content, user_id=7, channel_id=20, guild_id=30, direct=True)
        interaction.privacy_epoch = deletion.write_epoch(7)

        task = asyncio.create_task(runtime._handle_tedtalk_followup(message, interaction, item))
        await asyncio.wait_for(in_ai.wait(), 5)
        assert (await deletion.run(7)).complete
        release_ai.set()
        await asyncio.wait_for(task, 5)

        message.reply.assert_not_awaited()
        assert _rows_about((memory.db_path, memory.shared_db_path), 7) == {}

    asyncio.run(check())
