"""Regressions for the November audit: reply clean-up, mentions, delivery, privacy, safety and uploads."""

import asyncio
from functools import wraps
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import discord
import pytest

from narration import chunk_text, neutralize_mass_mentions, strip_narration


def async_test(function):
    @wraps(function)
    def wrapped(*args, **kwargs):
        return asyncio.run(function(*args, **kwargs))

    return wrapped


@pytest.fixture
def runtime(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    import bot

    monkeypatch.setattr(bot.bot._connection, "user", NS(id=999, bot=True), raising=False)
    return bot


@pytest.fixture
def memory(tmp_path):
    import memory as memory_module

    store = memory_module.Memory("scaramouche", db_path=str(tmp_path / "scaramouche.db"),
                                 shared_db_path=str(tmp_path / "shared.db"))
    asyncio.run(store.init())
    return store


# ── reply clean-up ───────────────────────────────────────────────────────────
@pytest.mark.parametrize("text", [
    "The answer is **42**, obviously.",
    "I do *not* care about that",
    "You are *never* going to win",
    "Compute f(x) = (x+1)^2 then check (see page 4).",
    "They said the library closes at 5.",
    "Which Archon? [ANSWER: Ei] [SOURCE: Inazuma]",
    "It was released in 2020 [1] and updated later [2].",
    "Sources:\n[1] Boiling - <https://en.wikipedia.org/wiki/Boiling_(disambiguation)>",
    "* item one\n* item two\n2 * 3 * 4 = 24",
])
def test_ordinary_content_survives_narration_stripping(text):
    assert strip_narration(text) == text


def test_stage_directions_still_go():
    assert strip_narration("*smirks* Pathetic. (sighs heavily) Try again. [he rolls his eyes] Fine.") == "Pathetic. Try again. Fine."
    assert strip_narration("Scaramouche muttered, Tch. How quaint.") == "Tch. How quaint."
    assert strip_narration("[voice message] Spare me.") == "Spare me."
    assert strip_narration("*sigh*") == "sigh"


def test_mass_and_raw_mentions_never_survive():
    out = strip_narration("@everyone and @here, ask <@123456789012345678> or <@&55>. @herewhat")
    for token in ("@everyone", "@here", "<@123456789012345678>", "<@&55>"):
        assert token not in out
    assert "<@&" not in neutralize_mass_mentions("<@&<@&1>1>").replace("<@& 1>", "")
    assert neutralize_mass_mentions("@@everyone") == "everyone"


def test_chunking_keeps_every_word_under_the_limit():
    text = "A fairly ordinary sentence about nothing at all. " * 120
    pieces = chunk_text(text, 1900)
    assert len(pieces) > 1 and all(len(p) <= 1900 for p in pieces)
    assert " ".join(pieces).split() == text.split()


def test_cleanup_is_cheap_on_hostile_text():
    import time

    started = time.perf_counter()
    for text in ("*a* " * 30000, "(" * 100000, "* a" * 40000, "@" * 200000, "<@&" * 50000):
        strip_narration(text)
    assert time.perf_counter() - started < 3


# ── delivery ─────────────────────────────────────────────────────────────────
def test_bot_never_pings_everyone_or_roles_by_default(runtime):
    allowed = runtime.bot.allowed_mentions
    assert allowed is not None and not allowed.everyone and not allowed.roles and allowed.users


def _delivery_message(runtime, members=()):
    replies = []

    async def reply(content=None, **kwargs):
        if content and len(content) > 2000:
            raise discord.HTTPException(NS(status=400, reason="Bad Request", headers={}), "Must be 2000 or fewer in length.")
        replies.append(content)
        return NS(id=len(replies))

    guild = NS(id=30, get_member=lambda member_id: None, members=list(members))
    channel = NS(id=20, send=AsyncMock())
    message = NS(id=9, content="explain it", author=NS(id=7, display_name="User", mention="<@7>"), guild=guild,
                 channel=channel, reply=reply, attachments=[], reference=None, add_reaction=AsyncMock())
    return message, replies


def _patch_delivery(runtime, monkeypatch):
    for name in ("_record_assistant_delivery", "_record_delivered_reply", "_run_home_roommate_side_effect", "maybe_react"):
        monkeypatch.setattr(runtime, name, AsyncMock())
    monkeypatch.setattr(runtime, "troll", NS(after_reply=AsyncMock()))
    monkeypatch.setattr(runtime, "FISH_AUDIO_API_KEY", "")
    monkeypatch.setattr(runtime.random, "random", lambda: 0.99)


def _prepared():
    from message_pipeline import PreparedMessage

    return PreparedMessage(user={}, user_id=7, channel_id=20, guild_id=30, is_dm=False, is_owner=False, romance=False,
                           content="explain it", previous_last_active=0.0, reference_message=None)


@async_test
async def test_long_replies_are_split_instead_of_lost(runtime, monkeypatch):
    from interaction_policy import classify

    _patch_delivery(runtime, monkeypatch)
    message, replies = _delivery_message(runtime)
    long_reply = "A thorough explanation of the topic. " * 120
    assert await runtime._deliver_normal_reply(message, classify("explain it"), _prepared(), long_reply)
    pieces = replies + [call.args[0] for call in message.channel.send.await_args_list]
    assert len(pieces) >= 2 and all(len(p) <= 2000 for p in pieces)
    assert " ".join(pieces).split() == long_reply.split()


@async_test
async def test_mentions_survive_but_mass_pings_do_not(runtime, monkeypatch):
    from interaction_policy import classify

    _patch_delivery(runtime, monkeypatch)
    alice = NS(id=1, bot=False, display_name="Alice", name="alice", mention="<@1>")
    message, replies = _delivery_message(runtime, [alice])
    await runtime._deliver_normal_reply(message, classify("explain it"), _prepared(),
                                        "@everyone listen. @Alice, you are *not* forgiven.")
    sent = replies[0]
    assert "@everyone" not in sent
    assert "<@1>" in sent  # resolved after stripping, so it is no longer deleted again
    assert "*not*" in sent


@async_test
async def test_trivia_keeps_its_answer_tag(runtime, monkeypatch, memory):
    monkeypatch.setattr(runtime, "mem", memory)
    monkeypatch.setattr(runtime, "_qai_blocking", lambda prompt, max_tokens=200: "Which Archon rules Inazuma? [ANSWER: Ei] [SOURCE: Archon Quest]")
    monkeypatch.setattr(runtime, "_recent_reply_samples", AsyncMock(return_value=[]))
    monkeypatch.setattr(runtime, "_apply_phrase_policy", AsyncMock(side_effect=lambda reply, recent, **kw: reply))
    sent = []
    ctx = NS(author=NS(id=7, display_name="User"), channel=NS(id=20), guild=NS(id=30),
             reply=AsyncMock(side_effect=lambda text, **kw: sent.append(text)))
    await runtime.trivia_cmd.callback(ctx)
    trivia = await memory.get_active_trivia(20)
    assert trivia and trivia["answer"] == "Ei"  # the old stripper deleted [ANSWER: ...] before it was read
    assert "ANSWER" not in sent[0]


# ── privacy ──────────────────────────────────────────────────────────────────
EVERYONE = NS(id=0, name="@everyone")


def _server(guild_id, *, public=(), private=()):
    """A server whose @everyone can read the ``public`` channels but not the ``private`` ones."""
    guild = NS(id=guild_id, default_role=EVERYONE, channels=[], threads=[], get_member=lambda uid: None)
    for channel_id in (*public, *private):
        readable = channel_id in public
        guild.channels.append(NS(id=channel_id, guild=guild,
                                 permissions_for=lambda role, readable=readable: NS(view_channel=readable)))
    return guild


async def _seed_victim(memory, victim=222):
    await memory.upsert_user(victim, "victim#1", "Victim")
    await memory.track_channel(500, 50)   # this server
    await memory.track_channel(600, 60)   # another server
    await memory.add_message(victim, 500, "user", "public line said in this server")
    await memory.add_message(victim, 600, "user", "line said in a different server")
    await memory.add_message(victim, victim, "user", "PRIVATE DM: I failed my exams and lied about it")  # DM key = user id


@async_test
async def test_recent_messages_can_be_scoped_to_a_server(memory):
    await _seed_victim(memory)
    assert "PRIVATE DM: I failed my exams and lied about it" in await memory.get_recent_messages(222, 10)
    assert await memory.get_recent_messages(222, 10, guild_id=50) == ["public line said in this server"]
    assert set(await memory.get_recent_messages(222, 10, public_only=True)) == {
        "public line said in this server", "line said in a different server",
    }


@async_test
async def test_profiling_commands_never_read_dms_or_other_servers(runtime, monkeypatch, memory):
    await _seed_victim(memory)
    monkeypatch.setattr(runtime, "mem", memory)
    prompts = []

    async def fake_qai(prompt, max_tokens=200):
        prompts.append(prompt)
        return "A report."

    monkeypatch.setattr(runtime, "qai", fake_qai)
    await memory.track_channel(501, 50)   # a staff-only channel in this server
    await memory.add_message(222, 501, "user", "STAFF ROOM: line said in a private channel")
    author = NS(id=111, display_name="Asker", mention="<@111>", name="asker")
    victim = NS(id=222, display_name="Victim", mention="<@222>", name="victim")
    ctx = NS(author=author, guild=_server(50, public=(500,), private=(501,)), channel=NS(id=500),
             reply=AsyncMock(), send=AsyncMock(), message=NS(id=1))
    for name in ("blackmail", "stalk", "judge", "possess", "duel"):
        prompts.clear()
        await runtime.bot.get_command(name).callback(ctx, victim)
        seen = " ".join(prompts)
        assert "PRIVATE DM" not in seen, name
        assert "different server" not in seen, name
        assert "STAFF ROOM" not in seen, name   # a private channel is not quoted in a public one
        if name != "duel":
            assert "public line said in this server" in seen, name


@async_test
async def test_memories_in_a_server_are_sent_privately(runtime, monkeypatch, memory):
    await memory.upsert_user(7, "user#1", "User")
    await memory.add_memory_event(7, "confession", "something said in a DM", 5)
    monkeypatch.setattr(runtime, "mem", memory)
    author = NS(id=7, display_name="User", mention="<@7>", name="user", send=AsyncMock())
    ctx = NS(author=author, guild=NS(id=50), channel=NS(id=500), reply=AsyncMock(), send=AsyncMock())
    await runtime.memories_cmd.callback(ctx)
    assert author.send.await_count == 1 and "something said in a DM" in author.send.await_args.args[0]
    assert all("something said in a DM" not in str(call.args) for call in ctx.reply.await_args_list)


# ── safety ───────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("text", [
    "I'm suicidal", "thinking about self-harm", "I'm killing myself tonight", "I want to unalive myself", "i wanna kms",
    "I want to end my life", "I don't want to live anymore", "nobody would miss me if I was gone", "I took too many pills",
    "I want to die", "I'm going to kill myself", "I can't go on like this", "su1c1de", "k1ll myself", "s u i c i d e",
    "i want to killmyself", "kill\u200bmyself", "ki\u200bll myself", "end\u200bmy life", "i want to\u200bdie",
])
def test_crisis_phrasings_are_recognised(text):
    from awareness_features import classify_safety

    assert classify_safety(text).crisis


@pytest.mark.parametrize("text", [
    "this poison build is so broken lol", "can't go on vacation this year", "that boss knocked me unconscious lol",
    "I'm not okay with pineapple pizza", "I walked 5 kms", "suicide squad was fine", "I cut myself shaving",
    "Scaramouche is annoyingly dramatic", "I hurt myself at the gym",
])
def test_everyday_text_is_not_treated_as_an_emergency(text):
    from awareness_features import classify_safety

    assert not classify_safety(text).protective


class Typing:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def _guild_message(runtime, mid, content, *, mentions=()):
    author = NS(id=7, bot=False, name="user", display_name="User", mention="<@7>")
    channel = NS(id=20, typing=lambda: Typing(), fetch_message=AsyncMock(), send=AsyncMock())
    guild = NS(id=30, get_member=lambda member_id: None)
    return NS(id=mid, content=content, author=author, channel=channel, guild=guild, mentions=list(mentions),
              attachments=[], embeds=[], reference=None, reply=AsyncMock(), add_reaction=AsyncMock(),
              _state=runtime.bot._connection)


@async_test
async def test_no_unprompted_replies_to_messages_not_aimed_at_the_bot(runtime, monkeypatch):
    monkeypatch.setattr(runtime.bot, "get_context", AsyncMock(return_value=NS(command=None, prefix=None, invoked_with=None, valid=False)))
    from privacy_deletion import PrivacyDeletionCoordinator

    monkeypatch.setattr(runtime, "PRIVACY_DELETION", NS(is_pending=AsyncMock(return_value=False), write_epoch=lambda uid: 0,
                                                        writes=PrivacyDeletionCoordinator(":memory:", {}).writes))
    monkeypatch.setattr(runtime, "VOICE_COMMANDS", NS(maybe_leave=AsyncMock(return_value=False), maybe_join=AsyncMock(return_value=False)))
    monkeypatch.setattr(runtime, "HOME", NS(natural_proposal=AsyncMock(return_value=None)))
    priority = AsyncMock()
    routed = AsyncMock()
    monkeypatch.setattr(runtime, "_priority_reply", priority)
    monkeypatch.setattr(runtime, "_on_message_routed", routed)
    monkeypatch.setattr(runtime, "_interaction_session", AsyncMock(return_value=("", None)))

    def memory_for(user):
        return NS(upsert_user=AsyncMock(return_value=0.0), track_channel=AsyncMock(), get_user=AsyncMock(return_value=user),
                  is_muted=AsyncMock(return_value=False), add_message=AsyncMock())

    async def dispatch(mid, text, user, **kw):
        monkeypatch.setattr(runtime, "mem", memory_for(user))
        runtime._processed_msgs.discard(mid)
        await runtime._dispatch_message(_guild_message(runtime, mid, text, **kw))

    await dispatch(8001, "this poison build is so broken lol", {"proactive": True})
    await dispatch(8002, "I need tax advice for my side hustle", {"proactive": True})
    await dispatch(8003, "awful day at work, whatever", {"proactive": False})
    await dispatch(8004, "honestly i just want to die", {"proactive": True})
    await dispatch(8005, "i really want to die", {"proactive": True})
    assert priority.await_count == 0  # he is not a helper: nothing unprompted, whatever the message says
    bot_user = runtime.bot._connection.user
    await dispatch(8007, "I need tax advice", {"proactive": True}, mentions=[bot_user])
    assert priority.await_count == 1  # aimed at the bot: answered (in character, no protective instruction)


# ── !rank ────────────────────────────────────────────────────────────────────
@async_test
async def test_rank_lists_only_this_servers_people_by_this_servers_messages(runtime, monkeypatch, memory):
    await memory.track_channel(500, 50)
    await memory.track_channel(600, 60)
    for uid, name in ((1, "Alice"), (2, "Bob"), (77, "Stranger Elsewhere")):
        await memory.upsert_user(uid, name.lower(), name)
    for _ in range(3):
        await memory.add_message(1, 500, "user", "alice here")
    await memory.add_message(2, 500, "user", "bob here")
    for _ in range(9):
        await memory.add_message(1, 1, "user", "a DM line")          # DMs do not count
        await memory.add_message(77, 600, "user", "other server")   # neither do other servers
    monkeypatch.setattr(runtime, "mem", memory)
    monkeypatch.setattr(runtime, "qai", AsyncMock(return_value="Mediocre."))
    members = {1: NS(id=1, bot=False, display_name="Alice"), 2: NS(id=2, bot=False, display_name="Bob")}
    sent = []
    ctx = NS(author=NS(id=1), guild=NS(id=50, get_member=members.get), channel=NS(id=500),
             send=AsyncMock(side_effect=lambda *a, **k: sent.append(k.get("embed"))), reply=AsyncMock())
    await runtime.rank_cmd.callback(ctx)
    description = sent[0].description
    assert "**Alice** — 3 messages" in description and "**Bob** — 1 messages" in description
    assert "Stranger" not in description


# ── uploads ──────────────────────────────────────────────────────────────────
@async_test
async def test_tedtalk_refuses_a_zip_bomb_without_parsing_it(runtime, monkeypatch):
    import time
    from test_doc_extract import make_docx, zip_with_part

    bomb = zip_with_part("word/document.xml", 100_000_000, make_docx())
    attachment = NS(filename="notes.docx", content_type="", size=len(bomb), read=AsyncMock(return_value=bomb))
    sent = []
    ctx = NS(author=NS(id=7, display_name="User"), guild=None, channel=NS(id=20), message=NS(id=1),
             send=AsyncMock(side_effect=lambda text=None, **kw: sent.append(text)), typing=lambda: Typing())
    started = time.perf_counter()
    await runtime._do_tedtalk(ctx, attachment, None, 1)
    assert time.perf_counter() - started < 5
    assert any("far more data" in (text or "") for text in sent)


# ── integrations ─────────────────────────────────────────────────────────────
class _FakeResponse:
    def __init__(self, status, payload=None, headers=None):
        self.status, self.payload, self.headers = status, payload or {}, headers or {}

    async def json(self, content_type=None):
        return self.payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _FakeSession:
    def __init__(self, script, log):
        self.script, self.log = script, log

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def request(self, method, url, **kwargs):
        self.log.append(method)
        item = self.script.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


def _client(script, log):
    from integrations.http import AsyncJSONClient

    async def no_sleep(_delay):
        return None

    return AsyncJSONClient(session_factory=lambda **kw: _FakeSession(script, log), sleep=no_sleep)


@async_test
async def test_a_post_that_may_have_happened_is_not_sent_twice():
    from integrations.http import IntegrationError

    for failure in (_FakeResponse(503), asyncio.TimeoutError()):
        log = []
        client = _client([failure, _FakeResponse(200, {"id": "created twice"})], log)
        with pytest.raises(IntegrationError):
            await client.request("POST", "https://example.test/events", json={"summary": "x"})
        assert log == ["POST"]  # a duplicate calendar event / task / issue is worse than an error
    log = []
    client = _client([_FakeResponse(429, headers={"Retry-After": "0"}), _FakeResponse(200, {"ok": True})], log)
    assert await client.request("POST", "https://example.test/events") == {"ok": True}
    assert log == ["POST", "POST"]  # 429: nothing was done, so retrying is safe
    log = []
    client = _client([_FakeResponse(503), _FakeResponse(200, {"ok": True})], log)
    assert await client.request("GET", "https://example.test/events") == {"ok": True}
    assert log == ["GET", "GET"]


# ── what a server reply may bring up (second audit) ─────────────────────────
def test_the_audience_is_this_channel_plus_what_everyone_can_read(runtime):
    guild = _server(50, public=(500, 502), private=(501,))
    assert runtime._audience_channel_ids(NS(id=500, guild=guild)) == {500, 502}
    assert runtime._audience_channel_ids(NS(id=501, guild=guild)) == {500, 501, 502}  # the staff room may hear its own
    assert runtime._audience_channel_ids(NS(id=500), guild) == {500, 502}             # channel object without .guild
    assert runtime._audience_channel_ids(None) == set()


@async_test
async def test_a_last_statement_is_only_quoted_where_it_was_readable(runtime, monkeypatch, memory):
    await _seed_victim(memory)
    await memory.track_channel(501, 50)
    await memory.add_message(222, 501, "user", "STAFF ROOM: line said in a private channel")
    monkeypatch.setattr(runtime, "mem", memory)
    guild = _server(50, public=(500,), private=(501,))
    public, staff = NS(id=500, guild=guild), NS(id=501, guild=guild)
    assert await runtime._said_where_audience_can_read(222, "public line said in this server", public)
    assert not await runtime._said_where_audience_can_read(222, "PRIVATE DM: I failed my exams and lied about it", public)
    assert not await runtime._said_where_audience_can_read(222, "STAFF ROOM: line said in a private channel", public)
    assert await runtime._said_where_audience_can_read(222, "STAFF ROOM: line said in a private channel", staff)


# ── reminders are not lost ───────────────────────────────────────────────────
class _ReminderChannel:
    def __init__(self, channel_id, error=None):
        self.id, self.error, self.sent = channel_id, error, []

    async def send(self, text, **kwargs):
        if self.error:
            raise self.error
        self.sent.append(text)


def _http_error(cls, status):
    return getattr(discord, cls)(NS(status=status, reason="test"), "test")


async def _run_reminders(runtime, monkeypatch, memory, *, cached=None, fetched=None, user_error=None,
                         text="Pathetic. Water.", dm=None):
    monkeypatch.setattr(runtime, "mem", memory)
    monkeypatch.setattr(runtime.HOME, "tick", AsyncMock())
    monkeypatch.setattr(runtime, "qai", AsyncMock(return_value=text))
    monkeypatch.setattr(runtime.bot, "get_channel", lambda channel_id: cached)
    monkeypatch.setattr(runtime.bot, "fetch_channel", fetched or AsyncMock(side_effect=_http_error("NotFound", 404)))
    user = NS(id=7, display_name="User", mention="<@7>", create_dm=AsyncMock(return_value=dm))
    fetch_user = AsyncMock(side_effect=user_error) if user_error else AsyncMock(return_value=user)
    monkeypatch.setattr(runtime.bot, "fetch_user", fetch_user)
    await runtime.reminder_checker.coro()


async def _pending(memory):
    return [r["reminder"] for r in await memory.get_due_reminders()]


@async_test
async def test_a_reminder_in_an_uncached_channel_is_still_delivered(runtime, monkeypatch, memory):
    await memory.add_reminder(7, 77, "drink water", 0)
    channel = _ReminderChannel(77)
    await _run_reminders(runtime, monkeypatch, memory, fetched=AsyncMock(return_value=channel))
    assert channel.sent == ["<@7> Pathetic. Water."] and await _pending(memory) == []


@async_test
async def test_a_reminder_whose_channel_is_gone_goes_to_their_dms(runtime, monkeypatch, memory):
    await memory.add_reminder(7, 77, "drink water", 0)
    dm = _ReminderChannel(5)
    await _run_reminders(runtime, monkeypatch, memory, dm=dm)
    assert dm.sent == ["<@7> Pathetic. Water."] and await _pending(memory) == []


@async_test
async def test_a_failed_send_is_tried_again_later(runtime, monkeypatch, memory):
    await memory.add_reminder(7, 77, "drink water", 0)
    await _run_reminders(runtime, monkeypatch, memory, cached=_ReminderChannel(77, error=_http_error("HTTPException", 503)))
    assert await _pending(memory) == ["drink water"]  # it used to be marked done before sending and was lost
    channel = _ReminderChannel(77)
    await _run_reminders(runtime, monkeypatch, memory, cached=channel)
    assert channel.sent == ["<@7> Pathetic. Water."] and await _pending(memory) == []


@async_test
async def test_an_undeliverable_reminder_is_dropped_not_retried_forever(runtime, monkeypatch, memory):
    await memory.add_reminder(7, 77, "drink water", 0)
    await _run_reminders(runtime, monkeypatch, memory, cached=_ReminderChannel(77), user_error=_http_error("NotFound", 404))
    assert await _pending(memory) == []


@async_test
async def test_an_empty_reminder_line_still_reminds(runtime, monkeypatch, memory):
    await memory.add_reminder(7, 77, "drink water", 0)
    channel = _ReminderChannel(77)
    await _run_reminders(runtime, monkeypatch, memory, cached=channel, text="")
    assert channel.sent == ["<@7> drink water"]


# ── the gTTS fallback does not freeze the bot ────────────────────────────────
def test_the_gtts_fallback_runs_off_the_event_loop(monkeypatch):
    import sys
    import time
    import voice_handler

    seen = {}

    class SlowGTTS:
        def __init__(self, text, lang="en", slow=False, timeout=None, **kwargs):
            seen["timeout"] = timeout

        def write_to_fp(self, fp):
            time.sleep(0.25)  # a slow request to Google
            fp.write(b"mp3")

    monkeypatch.setitem(sys.modules, "gtts", NS(gTTS=SlowGTTS))

    async def scenario():
        started = time.perf_counter()
        ticks = []

        async def ticker():
            await asyncio.sleep(0.02)
            ticks.append(time.perf_counter() - started)

        audio, _ = await asyncio.gather(voice_handler.generate_tts_gtts("hello"), ticker())
        return audio, ticks[0]

    audio, tick = asyncio.run(scenario())
    assert audio == b"mp3"
    assert tick < 0.2  # the 20 ms timer fired while the request was still running (it used to wait 250 ms)
    assert seen["timeout"] == voice_handler.GTTS_REQUEST_TIMEOUT_S
