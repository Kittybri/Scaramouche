"""ASTRA's review of 7c3f9ea: two forgets close together, DM scenes, channel history after a forget, replies and
media made from someone deleted meanwhile, setup's profile read, voice-search asides, weather opt-out mid-lookup and
duplicate voice packets."""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from test_privacy_round5 import FRAME, _deletion_for, _discord_message, _text_mentioning  # noqa: F401
from test_privacy_round6 import _ctx, _forget_env, _paths
from test_voice_call_safety import _dispatching, _memory, _rows_about, _until_finished, runtime  # noqa: F401


def _two_people(runtime, monkeypatch, memory, deletion, prompts, reply="How dull."):
    def fake_create(**kwargs):
        prompts.append(str(kwargs["messages"]))
        return NS(choices=[NS(message=NS(content=reply))])

    monkeypatch.setattr(runtime.ai, "_clients", [NS(chat=NS(completions=NS(create=fake_create)))])
    me = NS(id=999, bot=True, display_name="Scaramouche")
    monkeypatch.setattr(runtime.bot._connection, "user", me, raising=False)
    monkeypatch.setattr(runtime, "_FORGOTTEN_TOPICS", {})
    return me


# ── two "!forget <topic>" messages sent close together ───────────────────────────────────────────────────────────
def test_two_forgets_sent_close_together_both_finish(runtime, monkeypatch, tmp_path):
    """ASTRA (7c3f9ea): "!forget Tuesday" and "!forget Wednesday" through the dispatcher, both admitted: the first
    waited for the second's write slot, the second for the first's turn; neither finished, and a full wipe of theirs
    queued behind them."""
    from test_audit_fixes import _guild_message

    async def check():
        memory = _memory(tmp_path)
        await memory.init()
        await memory.upsert_user(7, "user", "User")
        for day in ("Tuesday", "Wednesday"):
            await memory.add_message(7, 20, "user", f"My appointment is {day}.")
        deletion = await _deletion_for(memory)
        said = _forget_env(runtime, monkeypatch, memory, deletion)
        _dispatching(runtime, monkeypatch, memory, deletion, AsyncMock())
        both_admitted = asyncio.Event()
        arrived = []

        async def slow_setup(ctx, epoch=None):
            arrived.append(ctx.author.id)
            if len(arrived) == 2:
                both_admitted.set()
            await asyncio.wait_for(both_admitted.wait(), 5)      # both messages are under way before either forgets
            return {}

        monkeypatch.setattr(runtime, "_setup", slow_setup)

        async def get_context(message):
            return NS(command=runtime.forget_cmd, message=message, author=message.author, channel=message.channel,
                      guild=message.guild, prefix="!", invoked_with="forget", valid=True)

        async def invoke(ctx):
            await runtime.forget_cmd.callback(ctx, topic=ctx.message.content.split(None, 1)[1])

        monkeypatch.setattr(runtime.bot, "get_context", get_context)
        monkeypatch.setattr(runtime.bot, "invoke", invoke)
        monkeypatch.setattr(runtime, "command_context_matches", lambda ctx: True)
        for mid in (9701, 9702):
            runtime._processed_msgs.discard(mid)
        first = _guild_message(runtime, 9701, "!forget Tuesday")
        second = _guild_message(runtime, 9702, "!forget Wednesday")
        await asyncio.wait_for(asyncio.gather(
            runtime._dispatch_message(first), runtime._dispatch_message(second),
        ), 10)
        assert _text_mentioning(_paths(memory), "Tuesday") == set()
        assert _text_mentioning(_paths(memory), "Wednesday") == set()
        assert len(said) >= 2
        assert (await asyncio.wait_for(deletion.run(7), 10)).complete   # nothing left queued in front of a wipe

    asyncio.run(check())


# ── a DM's scene is forgotten where DM replies keep it ────────────────────────────────────────────────────────────
def test_a_forget_in_a_dm_clears_the_scene_dm_replies_wrote(runtime, monkeypatch, tmp_path):
    """ASTRA (7c3f9ea): a DM reply kept the scene under their user ID; "!forget appointment" in the DM searched the
    DM channel's ID, reported a removal, and the sentence stayed in scene_state.location."""

    async def check():
        memory = _memory(tmp_path)
        await memory.init()
        await memory.upsert_user(7, "user", "User")
        await memory.update_scene_state(7, location="waiting room before the appointment")   # as a DM reply keeps it
        await memory.update_scene_state(600, situation="talking about the appointment")      # older data, channel ID
        deletion = await _deletion_for(memory)
        _forget_env(runtime, monkeypatch, memory, deletion)
        dm = NS(author=NS(id=7, name="user", display_name="User", mention="<@7>"), channel=NS(id=600), guild=None)
        await runtime.forget_cmd.callback(dm, topic="appointment")
        assert _text_mentioning(_paths(memory), "appointment") == set()

    asyncio.run(check())


# ── channel history read again after a topic forget ──────────────────────────────────────────────────────────────
def test_channel_history_read_after_a_topic_forget_leaves_the_topic_out(runtime, monkeypatch, tmp_path):
    """ASTRA (7c3f9ea): Pearl's "!forget clinic" removed the stored record; while Kit's reply was prepared the bot
    read Discord history again, and the model got Pearl's clinic sentence twice (her message and Kit's quote)."""

    async def check():
        memory = _memory(tmp_path)
        await memory.init()
        for uid, name in ((8, "Kit"), (7, "Pearl")):
            await memory.upsert_user(uid, name.lower(), name)
        deletion = await _deletion_for(memory)
        _forget_env(runtime, monkeypatch, memory, deletion)
        prompts = []
        me = _two_people(runtime, monkeypatch, memory, deletion, prompts)
        earlier = datetime.now(timezone.utc) - timedelta(minutes=5)
        pearl = _discord_message(7, "Pearl", "My clinic appointment is Tuesday.", earlier)
        kit = _discord_message(8, "Kit", "Good luck with that", earlier + timedelta(seconds=30),
                               reference=NS(resolved=pearl, message_id=pearl.id))
        noted = NS(id=4242, author=me, content="Your clinic appointment, noted.", attachments=[],
                   created_at=earlier + timedelta(seconds=10), reference=NS(resolved=pearl, message_id=pearl.id))
        reading, go = asyncio.Event(), asyncio.Event()
        reads = [0]

        async def history(limit=None):
            reads[0] += 1
            yield kit
            if reads[0] == 1:
                reading.set()
                await go.wait()          # still collecting history when she forgets the topic
            yield noted                  # and his own reply to her, repeating it
            yield pearl

        channel = NS(id=44, history=history, guild=NS(me=me, members=[]))
        replying = asyncio.create_task(runtime.get_response(
            8, 44, "Scara, what do you make of that?", await memory.get_user(8), "Kit", "<@8>",
            channel_obj=channel, defer_delivery=True,
        ))
        await asyncio.wait_for(reading.wait(), 5)
        await runtime.forget_cmd.callback(_ctx(7, channel_id=44), topic="clinic")
        go.set()
        assert await asyncio.wait_for(replying, 10)
        # and a later reply, reading the channel afresh
        assert await asyncio.wait_for(runtime.get_response(
            8, 44, "Scara, anything new?", await memory.get_user(8), "Kit", "<@8>",
            channel_obj=channel, defer_delivery=True,
        ), 10)
        assert prompts
        assert all("clinic" not in prompt for prompt in prompts)
        assert any("Good luck with that" in prompt for prompt in prompts)

    asyncio.run(check())


# ── a reply made from someone's channel messages, then that person deleted ───────────────────────────────────────
def test_a_reply_made_from_a_deleted_persons_messages_is_neither_saved_nor_spoken(runtime, monkeypatch, tmp_path):
    """ASTRA (7c3f9ea): a draft used Pearl's channel history; the first learning write was paused while Pearl's wipe
    completed; resuming saved the clinic statement under Kit, and the voice-note sender's privacy check passed. Plain
    text already made may still go out (the owner's rule), unsaved."""
    from interaction_policy import classify
    from test_message_pipeline import fake_message, prepared

    async def check():
        memory = _memory(tmp_path)
        await memory.init()
        for uid, name in ((8, "Kit"), (7, "Pearl")):
            await memory.upsert_user(uid, name.lower(), name)
        deletion = await _deletion_for(memory)
        deletion.settle_seconds = 0.1
        _forget_env(runtime, monkeypatch, memory, deletion, reply="Pearl's clinic visit is Tuesday.")
        prompts = []
        me = _two_people(runtime, monkeypatch, memory, deletion, prompts, reply="Pearl's clinic visit is Tuesday.")
        earlier = datetime.now(timezone.utc) - timedelta(minutes=5)
        pearl = _discord_message(7, "Pearl", "My clinic appointment is Tuesday.", earlier)

        async def history(limit=None):
            yield pearl

        channel = NS(id=44, history=history, guild=NS(me=me, members=[]))
        learning, go = asyncio.Event(), asyncio.Event()

        async def paused_learning(context, still=None):
            learning.set()
            await go.wait()
            if still is None or still():
                await memory.add_message(8, 44, "user", "learned: Pearl's clinic visit is Tuesday")

        monkeypatch.setattr(runtime, "_apply_interaction_learning", paused_learning)
        message = fake_message(runtime, content="Scara, tell me in voice what Pearl said")
        interaction = classify(message.content, user_id=8, channel_id=44, guild_id=30)
        interaction.privacy_epoch = deletion.write_epoch(8)
        replying = asyncio.create_task(runtime.get_response(
            8, 44, message.content, await memory.get_user(8), "Kit", "<@8>",
            channel_obj=channel, defer_delivery=True, interaction=interaction,
        ))
        await asyncio.wait_for(learning.wait(), 5)
        wiping = asyncio.create_task(deletion.run(7))
        await asyncio.sleep(0.3)
        go.set()
        reply = await asyncio.wait_for(replying, 10)
        await asyncio.wait_for(wiping, 10)
        await _until_finished(deletion, 7)

        spoken = []

        async def send_voice(channel, text, **kwargs):
            still = kwargs.get("still")
            if still is not None and not still():
                raise runtime.ReplyWithdrawn()
            spoken.append(text)
            return True

        monkeypatch.setattr(runtime, "send_voice", send_voice)
        monkeypatch.setattr(runtime, "FISH_AUDIO_API_KEY", "set")
        monkeypatch.setattr(runtime, "maybe_react", AsyncMock())
        user = await memory.get_user(8)
        await runtime._deliver_normal_reply(message, interaction, _prepared_for(prepared, message, user), reply)
        assert spoken == []
        assert _text_mentioning(_paths(memory), "clinic") == set()

    asyncio.run(check())


def _prepared_for(prepared, message, user):
    import dataclasses

    return dataclasses.replace(prepared(content=message.content, user=user), user_id=8, channel_id=44)


# ── quoted media saved while its author is deleted ─────────────────────────────────────────────────────────────
def test_a_quoted_pictures_record_is_not_saved_when_its_author_is_deleted_during_the_save(runtime, monkeypatch, tmp_path):
    """ASTRA (7c3f9ea): paused after the first of the two delivery-record writes, the quoted author's wipe completed,
    and resuming saved the clinic-form description under the requester."""
    from interaction_policy import classify
    from test_message_pipeline import prepared

    async def check():
        memory = _memory(tmp_path)
        await memory.init()
        await memory.upsert_user(7, "kit", "Kit")
        await memory.upsert_user(2, "pearl", "Pearl")
        deletion = await _deletion_for(memory)
        deletion.settle_seconds = 0.1
        monkeypatch.setattr(runtime, "mem", memory)
        monkeypatch.setattr(runtime, "PRIVACY_DELETION", deletion)
        interaction = classify("what does this show?", user_id=7, channel_id=20, guild_id=30)
        interaction.privacy_epoch = deletion.write_epoch(7)
        interaction.reference_contributors = {2: deletion.write_epoch(2)}
        import aiosqlite

        real_connect = aiosqlite.connect
        connecting, go = asyncio.Event(), asyncio.Event()

        def paused_connect(*args, **kwargs):
            inner = real_connect(*args, **kwargs)

            class Paused:
                async def __aenter__(self):
                    db = await inner.__aenter__()
                    if not connecting.is_set():
                        connecting.set()
                        await go.wait()     # the save has reached the database when her wipe completes
                    return db

                async def __aexit__(self, *exc):
                    return await inner.__aexit__(*exc)

            return Paused()

        monkeypatch.setattr(aiosqlite, "connect", paused_connect)
        saving = asyncio.create_task(runtime._remember_media_delivery(
            NS(), interaction, prepared(content="what does this show?"), "image",
            "A clinic form for Tuesday.", None, interaction.reference_contributors,
        ))
        await asyncio.wait_for(connecting.wait(), 5)
        monkeypatch.setattr(aiosqlite, "connect", real_connect)
        wiping = asyncio.create_task(deletion.run(2))
        await asyncio.sleep(0.3)
        go.set()
        await asyncio.wait_for(asyncio.gather(saving, wiping), 10)
        await _until_finished(deletion, 2)
        assert _text_mentioning(_paths(memory), "clinic") == set()
        assert _text_mentioning(_paths(memory), "what does this show") == set()   # both messages, or neither

    asyncio.run(check())


# ── setup reads their profile inside its write ───────────────────────────────────────────────────────────────────
def test_setup_reads_the_profile_inside_its_write(runtime, monkeypatch, tmp_path):
    """ASTRA (7c3f9ea): _setup() guarded its upsert, then read the profile outside that write; the read made the
    preferences row again after the wipe had completed (it failed in ASTRA's full suite)."""

    async def check():
        memory = _memory(tmp_path)
        await memory.init()
        await memory.upsert_user(7, "seven", "Seven")
        deletion = await _deletion_for(memory)
        monkeypatch.setattr(runtime, "mem", memory)
        monkeypatch.setattr(runtime, "PRIVACY_DELETION", deletion)
        upserted, go = asyncio.Event(), asyncio.Event()
        real_preferences = memory.get_user_preferences

        async def paused_preferences(*args, **kwargs):
            upserted.set()          # their profile was read; its preferences row is made next
            await go.wait()
            return await real_preferences(*args, **kwargs)

        monkeypatch.setattr(memory, "get_user_preferences", paused_preferences)
        ctx = NS(author=NS(id=7, name="seven", display_name="Seven", mention="<@7>"), channel=NS(id=44), guild=NS(id=30))
        setting_up = asyncio.create_task(runtime._setup(ctx))
        await asyncio.wait_for(upserted.wait(), 5)
        deletion.settle_seconds = 0.1
        wiping = asyncio.create_task(deletion.run(7))
        await asyncio.sleep(0.3)
        go.set()
        await asyncio.wait_for(asyncio.gather(setting_up, wiping), 10)
        await _until_finished(deletion, 7)
        assert _rows_about(_paths(memory), 7) == {}

    asyncio.run(check())


# ── weather turned off while the place is being looked up ────────────────────────────────────────────────────────
def test_weather_turned_off_during_geocoding_sends_nothing_more(runtime, monkeypatch):
    """ASTRA (7c3f9ea): weather was turned off during geocoding; the bot still made three weather requests (one with
    the coordinates) and cached the result."""
    import aiohttp

    opted = {"in": True}

    async def geocode(location):
        opted["in"] = False             # they turn weather off meanwhile
        return (35.0, 135.7)

    requests = []

    class Session:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        def get(self, url):
            requests.append(url)
            raise AssertionError("no request after weather was turned off")

    monkeypatch.setattr(runtime, "_resolve_weather_location", geocode)
    monkeypatch.setattr(aiohttp, "ClientSession", Session)
    monkeypatch.setattr(runtime, "_weather_cache", {})

    async def still():
        return opted["in"]

    assert asyncio.run(runtime._fetch_nws_weather("Kyoto", still=still)) is None
    assert requests == [] and runtime._weather_cache == {}


# ── a duplicate voice packet never lends its state to the original ───────────────────────────────────────────────
def test_a_duplicate_packet_in_another_state_drops_the_audio():
    """ASTRA (7c3f9ea): a duplicate of a buffered packet arrived after a wipe started; the original took the newer
    stamp, and one 20 ms frame reached transcription."""
    from voice_conversation.receive import ReceiveBackend

    state = {"value": (3, False)}
    backend = ReceiveBackend(lambda: {2}, privacy_state=lambda uid: state["value"])
    backend.active = True
    backend.allows = lambda member: True
    packet = NS(ssrc=41, sequence=7, timestamp=960)
    assert backend.stamp(2, packet)
    state["value"] = (4, True)          # the duplicate arrives once her deletion is running
    assert backend.stamp(2, NS(ssrc=41, sequence=7, timestamp=960))
    backend.deliver(NS(id=2), packet, FRAME)
    assert backend.frames.empty()
    assert backend.metrics["privacy_stamp_conflicts"] == 1
    # a duplicate in the same state changes nothing
    state["value"] = (5, False)
    again = NS(ssrc=41, sequence=8, timestamp=1920)
    assert backend.stamp(2, again) and backend.stamp(2, again)
    backend.deliver(NS(id=2), again, FRAME)
    assert backend.frames.get_nowait()[3] == (5, False)
