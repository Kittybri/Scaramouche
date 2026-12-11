"""Round 6 of ASTRA's review (of b56ea90): a topic forget is a fence, not a race; what a deleted person wrote or showed
stays out of replies until they are made; and privacy state is taken where audio first arrives. Synthetic data,
temporary SQLite databases, a real deletion coordinator."""

import asyncio
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from test_privacy_round5 import (  # noqa: F401
    FRAME, _deletion_for, _discord_message, _hear_after, _received_call, _text_mentioning,
)
from test_voice_call_safety import _fast_load_context, _memory, _rows_about, _until_finished, runtime  # noqa: F401


def _paths(memory):
    return (memory.db_path, memory.shared_db_path)


def _ctx(uid, channel_id=20):
    return NS(author=NS(id=uid, name="kit", display_name="Kit", mention=f"<@{uid}>"),
              channel=NS(id=channel_id), guild=NS(id=30))


def _forget_env(runtime, monkeypatch, memory, deletion, *, reply="Your appointment, noted."):
    """get_response and !forget against this memory database and coordinator; what !forget touches elsewhere is
    stubbed. Returns the list of what he says to the forget."""
    monkeypatch.setattr(runtime, "mem", memory)
    monkeypatch.setattr(runtime, "PRIVACY_DELETION", deletion)
    monkeypatch.setattr(runtime, "_self_model_policy", lambda: NS(observe=AsyncMock()))
    monkeypatch.setattr(runtime, "_load_response_context", _fast_load_context(runtime))
    monkeypatch.setattr(runtime.ai, "_clients", [NS(chat=NS(completions=NS(
        create=lambda **kw: NS(choices=[NS(message=NS(content=reply))]),
    )))])
    monkeypatch.setattr(runtime.ai, "_idx", 0)
    monkeypatch.setattr(runtime, "VOICE_CONVERSATION", NS(
        features=NS(forget_user=AsyncMock()), forget_call_lines=AsyncMock(),
    ))
    for name, attr, value in (("TAROT_STORE", "forget", 0), ("CHAOS", "forget", None),
                              ("PC", "require_forget", None), ("WORLD", "forget", 0)):
        monkeypatch.setattr(getattr(runtime, name), attr, AsyncMock(return_value=value))
    monkeypatch.setattr(runtime.self_store, "forget_user_matches", AsyncMock(return_value={}))
    monkeypatch.setattr(runtime, "_setup", AsyncMock(return_value={}))
    # b56ea90 waited 10 s for learning before confirming; shortened so this runs quickly against it (no such wait now)
    monkeypatch.setattr(getattr(runtime, "TOPIC_FORGETS", NS()), "settle_seconds", 0.1, raising=False)
    said = []
    monkeypatch.setattr(runtime, "safe_reply", AsyncMock(side_effect=lambda ctx, text, **kw: said.append(text)))
    return said


# ── 1. !forget never deletes what is said after it, and never confirms while an older save can still land ─────────
def test_a_forget_waits_for_a_stalled_save_and_keeps_what_is_said_meanwhile(runtime, monkeypatch, tmp_path):
    """ASTRA (b56ea90) #1: learning about a Tuesday appointment stalled in its scene-memory write; "!forget
    appointment" confirmed; the user said their appointment moved to Thursday; the stalled write finished. The delayed
    cleanup then deleted the Thursday message, and Tuesday came back in scene_state.location."""

    async def check():
        memory = _memory(tmp_path)
        await memory.init()
        await memory.upsert_user(1, "kit", "Kit")
        deletion = await _deletion_for(memory)
        said = _forget_env(runtime, monkeypatch, memory, deletion)
        stalled, release = asyncio.Event(), asyncio.Event()
        real_scene = memory.update_scene_state

        async def stalling_scene(channel_id, **fields):
            if not stalled.is_set():
                stalled.set()
                await release.wait()
            return await real_scene(channel_id, **fields)

        monkeypatch.setattr(memory, "update_scene_state", stalling_scene)

        async def tell(text):
            return await runtime.get_response(1, 20, text, await memory.get_user(1), "Kit", "<@1>", defer_delivery=True)

        tuesday = asyncio.create_task(tell("My appointment is Tuesday at the clinic in the city."))
        await asyncio.wait_for(stalled.wait(), 5)
        forgetting = asyncio.create_task(runtime.forget_cmd.callback(_ctx(1), topic="appointment"))
        await asyncio.sleep(0.4)
        confirmed_while_stalled = list(said)
        thursday = asyncio.create_task(tell("Update: my appointment moved to Thursday morning."))
        await asyncio.sleep(0.3)
        release.set()
        await asyncio.wait_for(asyncio.gather(forgetting, tuesday, thursday), 20)

        assert confirmed_while_stalled == []           # not while the stalled write could still land
        assert said and ("dropped" in said[-1] or "Nothing" in said[-1])
        assert _text_mentioning(_paths(memory), "tuesday") == set()     # Tuesday is gone, scene included
        assert ("messages", "content") in _text_mentioning(_paths(memory), "thursday")   # Thursday is kept

    asyncio.run(check())


def test_a_forget_waits_for_their_message_under_way_and_not_for_its_own(runtime, monkeypatch, tmp_path):
    """The handling of each message holds a write slot, and some of its saves check nothing (the message itself, a
    joke, a nickname). A forget waits for every other handling of theirs to end before deleting, but not for the
    handling of the "!forget" message itself."""

    async def check():
        memory = _memory(tmp_path)
        await memory.init()
        await memory.upsert_user(7, "seven", "Seven")
        deletion = await _deletion_for(memory)
        _forget_env(runtime, monkeypatch, memory, deletion)
        go = asyncio.Event()

        async def earlier_message():
            async with deletion.writes(7):
                await go.wait()
                await memory.add_message(7, 20, "user", "My appointment is Tuesday.")   # an unchecked save

        async def the_forget_message():
            async with deletion.writes(7):                # its own handling's slot
                await runtime.forget_cmd.callback(_ctx(7), topic="appointment")

        earlier = asyncio.create_task(earlier_message())
        await asyncio.sleep(0.05)
        forgetting = asyncio.create_task(the_forget_message())
        await asyncio.sleep(0.3)
        assert not forgetting.done()                     # waits for the earlier message...
        go.set()
        await asyncio.wait_for(asyncio.gather(earlier, forgetting), 10)   # ...and not for itself
        assert _text_mentioning(_paths(memory), "appointment") == set()

    asyncio.run(check())


# ── 2. a forget withdraws replies already being typed or delivered ─────────────────────────────────────────────
@pytest.mark.parametrize("paused_in", ["typing", "delivery"])
def test_a_forget_during_typing_or_delivery_leaves_nothing_behind(runtime, monkeypatch, tmp_path, paused_in):
    """ASTRA (b56ea90) #2: paused in his typing delay, "!forget appointment" completed, and the message then went into
    messages, memory_bank, callback_memory and scene_state; paused in delivery, the reply returned to SQLite after the
    forget had left zero matches. The reply itself may still go out (the owner's decision for text replies)."""
    from interaction_policy import classify
    from test_message_pipeline import fake_message, prepared

    async def check():
        memory = _memory(tmp_path)
        await memory.init()
        await memory.upsert_user(7, "seven", "Seven")
        deletion = await _deletion_for(memory)
        _forget_env(runtime, monkeypatch, memory, deletion)
        content = "Remember this, my appointment is Tuesday at the clinic in the city."
        message = fake_message(runtime, content=content)
        interaction = classify(content, user_id=7, channel_id=20, guild_id=30)
        interaction.privacy_epoch = deletion.write_epoch(7)          # taken when the message arrived
        item = prepared(content=content, user=await memory.get_user(7))
        paused, release = asyncio.Event(), asyncio.Event()

        async def pause(*args, **kwargs):
            paused.set()
            await release.wait()

        if paused_in == "typing":
            monkeypatch.setattr(runtime, "typing_delay", pause)
        else:
            monkeypatch.setattr(runtime, "typing_delay", AsyncMock())
            message.reply = AsyncMock(side_effect=pause)

        async def handle():
            reply = await runtime._generate_normal_reply(message, interaction, item, "")
            if reply:
                await runtime._deliver_normal_reply(message, interaction, item, reply)

        handling = asyncio.create_task(handle())
        await asyncio.wait_for(paused.wait(), 5)
        await asyncio.wait_for(runtime.forget_cmd.callback(_ctx(7), topic="appointment"), 10)
        release.set()
        await asyncio.wait_for(handling, 10)
        assert _text_mentioning(_paths(memory), "appointment") == set()

    asyncio.run(check())


# ── 3. a message written while its author's data was being deleted is not used after the deletion ──────────────
def test_the_deletion_cutoff_is_when_the_deletion_finished(tmp_path):
    """ASTRA (b56ea90) #3: the cutoff was the deletion's start, so a message written while it ran became usable once
    it finished. It is now when the deletion finished, in memory and (for a restart) from the jobs ledger."""
    from privacy_deletion import PrivacyDeletionCoordinator

    async def check():
        memory = _memory(tmp_path)
        await memory.init()
        paused, go = asyncio.Event(), asyncio.Event()

        async def slow(uid):
            paused.set()
            await go.wait()

        deletion = PrivacyDeletionCoordinator(memory.db_path, {"memory_local": memory.reset_user_local, "slow": slow})
        running = asyncio.create_task(deletion.run(7))
        await asyncio.wait_for(paused.wait(), 5)
        written_during = time.time()
        await asyncio.sleep(0.02)
        go.set()
        assert (await running).complete
        assert await deletion.deletion_cutoff(7) >= written_during
        restarted = PrivacyDeletionCoordinator(memory.db_path, {})
        assert await restarted.deletion_cutoff(7) >= written_during

    asyncio.run(check())


@pytest.mark.parametrize("restart", [False, True])
def test_duo_autoplay_never_answers_a_message_written_during_its_authors_deletion(
    runtime, monkeypatch, tmp_path, restart,
):
    """ASTRA (b56ea90) #3, through the real duo autoplay loop: Pearl wrote while her deletion ran; once it finished,
    the AI got her statement, he replied, and five rows were made again across four tables."""
    from privacy_deletion import PrivacyDeletionCoordinator

    async def check():
        memory = _memory(tmp_path)
        await memory.init()
        for uid, name in ((8, "Kit"), (7, "Pearl")):
            await memory.upsert_user(uid, name.lower(), name)
        paused, go = asyncio.Event(), asyncio.Event()

        async def slow(uid):
            paused.set()
            await go.wait()

        def coordinator(stages=None):
            return PrivacyDeletionCoordinator(memory.db_path, stages or {
                "memory_local": memory.reset_user_local, "memory_shared": memory.reset_user_shared,
            })

        deletion = coordinator({
            "memory_local": memory.reset_user_local, "memory_shared": memory.reset_user_shared, "slow": slow,
        })
        running = asyncio.create_task(deletion.run(7))
        await asyncio.wait_for(paused.wait(), 5)
        pearl_said = _discord_message(7, "Pearl", "My clinic appointment is Tuesday.", datetime.now(timezone.utc))
        await asyncio.sleep(0.02)
        go.set()
        assert (await running).complete
        monkeypatch.setattr(runtime, "PRIVACY_DELETION", coordinator() if restart else deletion)
        await memory.set_duo_session(
            44, "argue", "pineapple on pizza", runtime.PARTNER_NAME,
            initiator_user_id=8, awaiting_bot=runtime.BOT_NAME, autoplay_turns=2, autoplay_delay=2,
        )
        with sqlite3.connect(memory.shared_db_path) as db:
            db.execute("UPDATE duo_sessions SET next_autoplay_ts=? WHERE channel_id=44", (time.time() - 10,))
        monkeypatch.setattr(runtime, "mem", memory)
        monkeypatch.setattr(runtime, "_learn_user_state", AsyncMock())
        monkeypatch.setattr(runtime, "_self_model_policy", lambda: NS(observe=AsyncMock()))
        monkeypatch.setattr(runtime, "_load_response_context", _fast_load_context(runtime))
        prompts = []

        def fake_create(**kwargs):
            prompts.append(str(kwargs["messages"]))
            return NS(choices=[NS(message=NS(content="Pineapple is a crime."))])

        monkeypatch.setattr(runtime.ai, "_clients", [NS(chat=NS(completions=NS(create=fake_create)))])
        monkeypatch.setattr(runtime.ai, "_idx", 0)

        async def history(limit=8):
            yield pearl_said

        channel = NS(id=44, guild=NS(id=30), history=history, send=AsyncMock())
        scans = [0]

        async def fake_sleep(delay, *args):
            if delay == 8:
                scans[0] += 1

        monkeypatch.setattr(runtime.bot, "wait_until_ready", AsyncMock())
        monkeypatch.setattr(runtime.bot, "is_closed", lambda: scans[0] >= 1)
        monkeypatch.setattr(runtime.bot, "get_channel", lambda cid: channel if cid == 44 else None)
        monkeypatch.setattr(runtime.asyncio, "sleep", fake_sleep)
        await asyncio.wait_for(runtime._duo_autoplay_loop(), 5)

        channel.send.assert_not_awaited()
        assert all("clinic" not in prompt for prompt in prompts)
        assert _rows_about(_paths(memory), 7) == {}

    asyncio.run(check())


# ── 4. a deletion that completes while channel history is read keeps its words out of the reply ────────────────
def test_channel_context_is_read_again_when_a_quoted_person_is_deleted_before_the_reply(runtime, monkeypatch, tmp_path):
    """ASTRA (b56ea90) #4: Kit replied to Pearl; Pearl's deletion completed while history was still being collected.
    Her message had already passed its check, so the AI got her statement twice (her message and the quote)."""
    from privacy_deletion import PrivacyDeletionCoordinator

    async def check():
        memory = _memory(tmp_path)
        await memory.init()
        for uid, name in ((8, "Kit"), (7, "Pearl")):
            await memory.upsert_user(uid, name.lower(), name)
        deletion = PrivacyDeletionCoordinator(memory.db_path, {
            "memory_local": memory.reset_user_local, "memory_shared": memory.reset_user_shared,
        })
        _forget_env(runtime, monkeypatch, memory, deletion)
        prompts = []

        def fake_create(**kwargs):
            prompts.append(str(kwargs["messages"]))
            return NS(choices=[NS(message=NS(content="How dull."))])

        monkeypatch.setattr(runtime.ai, "_clients", [NS(chat=NS(completions=NS(create=fake_create)))])
        me = NS(id=999, bot=True, display_name="Scaramouche")
        monkeypatch.setattr(runtime.bot._connection, "user", me, raising=False)
        earlier = datetime.now(timezone.utc) - timedelta(minutes=5)
        pearl = _discord_message(7, "Pearl", "My clinic appointment is Tuesday.", earlier)
        kit = _discord_message(8, "Kit", "Good luck with that", earlier + timedelta(seconds=30),
                               reference=NS(resolved=pearl, message_id=pearl.id))
        reading, go = asyncio.Event(), asyncio.Event()
        reads = [0]

        async def history(limit=None):
            reads[0] += 1
            yield kit
            if reads[0] == 1:
                reading.set()
                await go.wait()          # still collecting history when her deletion completes
            yield pearl

        channel = NS(id=44, history=history, guild=NS(me=me, members=[]))
        replying = asyncio.create_task(runtime.get_response(
            8, 44, "Scara, what do you make of that?", await memory.get_user(8), "Kit", "<@8>",
            channel_obj=channel, defer_delivery=True,
        ))
        await asyncio.wait_for(reading.wait(), 5)
        assert (await deletion.run(7)).complete
        go.set()
        reply = await asyncio.wait_for(replying, 10)

        assert prompts and reply
        assert all("clinic" not in prompt and "Tuesday" not in prompt for prompt in prompts)
        assert any("Good luck with that" in prompt for prompt in prompts)    # Kit's own words are still there

    asyncio.run(check())


# ── 5. a picture or video in the message being replied to stops when its author is deleted ─────────────────────
@pytest.mark.parametrize("kind", ["image", "video"])
def test_a_quoted_picture_or_video_is_dropped_when_its_author_is_deleted_meanwhile(runtime, monkeypatch, tmp_path, kind):
    """ASTRA (b56ea90) #5: Kit replied to Pearl's attachment asking what it shows; Pearl's deletion completed while it
    was being read; the media still reached the vision model, he replied, and the answer was saved under Kit."""
    from interaction_policy import classify
    from privacy_deletion import PrivacyDeletionCoordinator
    from test_message_pipeline import fake_message, prepared

    async def check():
        memory = _memory(tmp_path)
        await memory.init()
        await memory.upsert_user(7, "kit", "Kit")
        await memory.upsert_user(2, "pearl", "Pearl")
        deletion = PrivacyDeletionCoordinator(memory.db_path, {
            "memory_local": memory.reset_user_local, "memory_shared": memory.reset_user_shared,
        })
        monkeypatch.setattr(runtime, "mem", memory)
        monkeypatch.setattr(runtime, "PRIVACY_DELETION", deletion)
        reading, go = asyncio.Event(), asyncio.Event()

        async def read(use_cached=True):
            reading.set()
            await go.wait()
            return b"\x89PNG" + b"0" * 64

        if kind == "image":
            attachment = NS(filename="scan.png", content_type="image/png", size=68, read=read)
        else:
            attachment = NS(filename="scan.mp4", content_type="video/mp4", size=68, read=read)
        pearl_post = NS(
            id=555, author=NS(id=2, bot=False, display_name="Pearl", name="pearl"), content="",
            created_at=datetime.now(timezone.utc) - timedelta(minutes=2), attachments=[attachment], reference=None,
        )
        message = fake_message(runtime, content="what does this show?",
                               reference=NS(message_id=555, resolved=pearl_post))
        interaction = classify(message.content, user_id=7, channel_id=20, guild_id=30)
        interaction.privacy_epoch = deletion.write_epoch(7)
        quoted = await runtime._resolve_reference(message, interaction)
        assert quoted is pearl_post
        vision = AsyncMock(return_value="It shows a clinic form for Tuesday.")
        monkeypatch.setattr(runtime, "_vision_image_reply", vision)
        provider = Mock(return_value=NS(choices=[NS(message=NS(content="A clinic form for Tuesday."))]))
        monkeypatch.setattr(runtime.ai, "call_with_retry", provider)
        monkeypatch.setattr(runtime, "_extract_frames_blocking", lambda data, count: [(b"frame", "image/jpeg")])
        monkeypatch.setattr(runtime, "maybe_react", AsyncMock())

        handling = asyncio.create_task(runtime._handle_media(message, interaction, prepared(
            content=message.content, reference=quoted, user=await memory.get_user(7),
        )))
        await asyncio.wait_for(reading.wait(), 5)
        assert (await deletion.run(2)).complete
        go.set()
        await asyncio.wait_for(handling, 10)

        vision.assert_not_awaited()
        provider.assert_not_called()
        assert all("clinic" not in str(call) for call in message.reply.await_args_list)
        assert _text_mentioning(_paths(memory), "clinic") == set()

    asyncio.run(check())


# ── 6. audio held by the jitter buffer and decoder keeps the state its packet arrived in ───────────────────────
def test_decoded_audio_carries_the_privacy_state_its_packet_arrived_with():
    """ASTRA (b56ea90) #6: the packet decoder and its jitter buffer (up to 10 packets, about 200 ms) hold audio before
    ReceiveBackend.accept() sees it; one buffered packet gave 320 deletion-affected samples to the next utterance.
    The state is now taken in the packet callback, before the buffer, and carried to the decoded audio."""
    from voice_conversation.receive import ReceiveBackend

    state = {"value": (3, True)}          # her deletion is running when the packet arrives
    backend = ReceiveBackend(lambda: {2}, privacy_state=lambda uid: state["value"])
    backend.active = True
    backend.allows = lambda member: True
    packet = NS(ssrc=41, sequence=7, timestamp=960)
    assert backend.stamp(2, packet)
    state["value"] = (4, False)           # finished by the time the decoder releases it
    backend.deliver(NS(id=2), packet, FRAME * 1)
    assert backend.frames.get_nowait()[3] == (3, True)
    # a packet the callback never saw has no trustworthy state: its audio is dropped (ASTRA's review of 7c3f9ea)
    backend.deliver(NS(id=2), NS(ssrc=41, sequence=8, timestamp=1920), FRAME)
    assert backend.frames.empty() and backend.metrics["unstamped_audio_drops"] == 1
    # an unreadable state drops the packet before it is buffered
    backend.privacy_state = Mock(side_effect=RuntimeError("down"))
    assert backend.stamp(2, NS(ssrc=41, sequence=9, timestamp=2880)) is False
    assert backend.metrics["privacy_state_failures"] == 1


def test_the_packet_callback_stamps_before_the_jitter_buffer_and_the_sink_carries_it():
    """The live reader stamps each packet before packet_router.feed_rtp() (the jitter buffer and decoder), and the
    sink hands the decoded audio over with its packet, never reading the state anew."""
    import inspect

    from voice_conversation import receive

    source = inspect.getsource(receive.ReceiveBackend.client_class)
    assert source.index("backend.stamp(uid, packet)") < source.index("self.packet_router.feed_rtp(packet)")
    start = inspect.getsource(receive.ReceiveBackend.start)
    assert "backend.deliver(member, data.packet, data.pcm)" in start
    assert "backend.accept(member, data.pcm)" not in start


# ── 9. proactive weather: rechecked before the provider; their cooldowns go with their data ─────────────────────
def test_weather_is_not_looked_up_when_their_data_is_deleted_while_the_channel_is_found(runtime, monkeypatch, tmp_path):
    """ASTRA (b56ea90) #9: a deletion completed while their last channel was looked up, and their deleted location
    still went to the weather lookup."""

    async def check():
        memory = _memory(tmp_path)
        await memory.init()
        await memory.upsert_user(7, "seven", "Seven")
        await memory.set_weather_location(7, "Kyoto")
        await memory.add_message(7, 9, "user", "hello")
        deletion = await _deletion_for(memory)
        monkeypatch.setattr(runtime, "mem", memory)
        monkeypatch.setattr(runtime, "PRIVACY_DELETION", deletion)
        monkeypatch.setattr(runtime, "_is_in_quiet_hours", lambda candidate: False)
        member = NS(mention="<@7>")
        guild = NS(me=object(), get_member=lambda uid: member if uid == 7 else None)
        channel = NS(id=9, guild=guild, permissions_for=lambda _: NS(send_messages=True), send=AsyncMock())
        monkeypatch.setattr(runtime.bot, "get_channel", lambda cid: channel if cid == 9 else None)
        monkeypatch.setattr(runtime.bot, "wait_until_ready", AsyncMock())
        scans = [0]

        async def fake_sleep(seconds, *args):
            scans[0] += 1

        monkeypatch.setattr(runtime.bot, "is_closed", lambda: scans[0] >= 2)
        monkeypatch.setattr(runtime.asyncio, "sleep", fake_sleep)
        looking, go = asyncio.Event(), asyncio.Event()
        real_last = memory.get_user_last_channel

        async def last_channel(uid):
            looking.set()
            await go.wait()
            return await real_last(uid) or 9

        monkeypatch.setattr(memory, "get_user_last_channel", last_channel)
        fetch = AsyncMock(return_value={"place": "Kyoto", "forecast": "Severe storms", "temperature": 70,
                                        "temperature_unit": "F", "wind_speed": "10 mph", "wind_direction": "W"})
        monkeypatch.setattr(runtime, "_fetch_nws_weather", fetch)
        task = asyncio.create_task(runtime._weather_proactive_loop())
        await asyncio.wait_for(looking.wait(), 5)
        assert (await deletion.run(7)).complete
        go.set()
        await asyncio.wait_for(task, 5)
        fetch.assert_not_awaited()
        channel.send.assert_not_awaited()

    asyncio.run(check())


def test_a_deletion_removes_their_cooldowns(tmp_path):
    """ASTRA (b56ea90) #9: a wipe left their 86,400-second weather cooldown. Every cooldown scoped to them goes now;
    other people's stay."""

    async def check():
        memory = _memory(tmp_path)
        await memory.init()
        await memory.upsert_user(7, "seven", "Seven")
        for scope, key in (("user:7", "weather_proactive"), ("user:7", "status_change"), ("user:70", "avatar_change"),
                           ("user:8", "weather_proactive")):
            assert await memory.consume_phrase(scope, key, 86400)
        deletion = await _deletion_for(memory)
        assert (await deletion.run(7)).complete
        with sqlite3.connect(memory.db_path) as db:
            left = sorted(row[0] for row in db.execute("SELECT scope FROM phrase_cooldowns"))
        assert left == ["user:70", "user:8"]

    asyncio.run(check())


# ── 10. quiz setup makes nothing again after a deletion, and a forgotten line is not saved as a quiz ────────────
def test_quiz_setup_does_not_make_their_account_again_after_a_deletion(runtime, monkeypatch, tmp_path):
    """ASTRA (b56ea90) #10: paused in _setup() just before the user upsert while the deletion completed: users,
    user_preferences and shared_users rows were made again (the quiz itself was stopped afterwards)."""

    async def check():
        memory = _memory(tmp_path)
        await memory.init()
        await memory.upsert_user(7, "seven", "Seven")
        deletion = await _deletion_for(memory)
        monkeypatch.setattr(runtime, "mem", memory)
        monkeypatch.setattr(runtime, "PRIVACY_DELETION", deletion)
        said = []
        monkeypatch.setattr(runtime, "safe_reply", AsyncMock(side_effect=lambda ctx, text, **kw: said.append(text)))
        upserting, go = asyncio.Event(), asyncio.Event()
        real_upsert = memory.upsert_user

        async def paused_upsert(*args, **kwargs):
            upserting.set()
            await go.wait()
            return await real_upsert(*args, **kwargs)

        monkeypatch.setattr(memory, "upsert_user", paused_upsert)
        ctx = NS(author=NS(id=7, name="seven", display_name="Seven", mention="<@7>", __str__=lambda self: "seven"),
                 channel=NS(id=44), guild=NS(id=30))
        quizzing = asyncio.create_task(runtime.popquiz_cmd.callback(ctx))
        await asyncio.wait_for(upserting.wait(), 5)
        await deletion.run(7)
        go.set()
        await asyncio.wait_for(quizzing, 10)
        await _until_finished(deletion, 7)
        assert _rows_about(_paths(memory), 7) == {}
        assert said == []

    asyncio.run(check())


def test_a_quiz_line_forgotten_while_the_quiz_is_prepared_is_not_saved(runtime, monkeypatch, tmp_path):
    """ASTRA (b56ea90) #10: a topic forget after the quiz material was read let the forgotten answer be saved back into
    active_trivia."""
    from test_privacy_round5 import LINE, _age_messages, _trivia_rows

    async def check():
        memory = _memory(tmp_path)
        await memory.init()
        await memory.upsert_user(7, "seven", "Seven")
        await memory.add_message(7, 44, "assistant", LINE)
        _age_messages(memory.db_path)
        deletion = await _deletion_for(memory)
        said = _forget_env(runtime, monkeypatch, memory, deletion)
        reading, go = asyncio.Event(), asyncio.Event()
        real_material = memory.get_quizable_assistant_message

        async def material(*args, **kwargs):
            found = await real_material(*args, **kwargs)
            reading.set()
            await go.wait()
            return found

        monkeypatch.setattr(memory, "get_quizable_assistant_message", material)
        quizzing = asyncio.create_task(runtime.popquiz_cmd.callback(_ctx(7, 44)))
        await asyncio.wait_for(reading.wait(), 5)
        await asyncio.wait_for(runtime.forget_cmd.callback(_ctx(7, 44), topic="clinic"), 10)
        go.set()
        await asyncio.wait_for(quizzing, 10)
        assert _trivia_rows(memory.db_path) == []
        assert all("clinic" not in text for text in said)

    asyncio.run(check())


# ── 11. a reminder forgotten while it is being prepared does not reach the AI ─────────────────────────────────
def test_a_reminder_forgotten_while_it_is_prepared_never_reaches_the_ai(runtime, monkeypatch, tmp_path):
    """ASTRA (b56ea90) #11: "!forget clinic" removed the reminder while the AI helper loaded recent replies; its text
    still reached the provider (the Discord message was stopped)."""

    async def check():
        memory = _memory(tmp_path)
        await memory.init()
        await memory.upsert_user(7, "seven", "Seven")
        await memory.add_reminder(7, 44, "your clinic appointment", time.time() - 5)
        deletion = await _deletion_for(memory)
        _forget_env(runtime, monkeypatch, memory, deletion)
        monkeypatch.setattr(runtime.HOME, "tick", AsyncMock())
        loading, go = asyncio.Event(), asyncio.Event()

        async def recent_samples(*args, **kwargs):
            loading.set()
            await go.wait()
            return []

        monkeypatch.setattr(runtime, "_recent_reply_samples", recent_samples)
        provider = Mock(return_value="Don't be late to the clinic.")
        monkeypatch.setattr(runtime, "_qai_blocking", provider)
        channel = NS(id=44, send=AsyncMock())
        monkeypatch.setattr(runtime.bot, "get_channel", lambda cid: channel if cid == 44 else None)
        monkeypatch.setattr(runtime.bot, "fetch_user", AsyncMock(return_value=NS(
            id=7, display_name="Seven", mention="<@7>", create_dm=AsyncMock(return_value=channel),
        )))
        task = asyncio.create_task(runtime.reminder_checker.coro())
        await asyncio.wait_for(loading.wait(), 5)
        await asyncio.wait_for(runtime.forget_cmd.callback(_ctx(7, 44), topic="clinic"), 10)
        go.set()
        await asyncio.wait_for(task, 10)
        provider.assert_not_called()
        channel.send.assert_not_awaited()

    asyncio.run(check())


# ── 12. while their deletion is unfinished, a credential said aloud prompts nothing ────────────────────────────
@pytest.mark.parametrize("said", ["credential", "leave"])
def test_nothing_they_say_is_acted_on_while_their_deletion_is_unfinished_but_leave(tmp_path, said):
    """ASTRA (b56ea90) #12: a deletion that failed its last stage stayed pending; an addressed credential still got
    two warning chunks, playback, transcript lines and feature callbacks. A spoken leave is still obeyed."""
    from voice_conversation.session import CREDENTIAL_WARNING

    async def check():
        leave = AsyncMock()
        text = "Scaramouche, my password is hunter2222" if said == "credential" else "Scaramouche, leave the call."
        memory, deletion, s, backend, spies, paused, release = _received_call(tmp_path, text, on_spoken_leave=leave)
        await memory.init()

        async def failing(uid):
            raise RuntimeError("stage failed")

        deletion.stages["late_stage"] = failing
        result = await deletion.run(2)
        assert not result.complete and await deletion.is_pending(2) and not deletion.deleting(2)
        for _ in range(25):
            backend.accept(NS(id=2), FRAME)
        await _hear_after(s, lambda: s.leave_requested or s.metrics["discarded_deletion_pending"]
                          or spies.synthesize.await_count)
        if said == "credential":
            assert s.metrics["discarded_deletion_pending"] == 1
        assert all(CREDENTIAL_WARNING not in str(call) for call in spies.synthesize.await_args_list)
        spies.feature.assert_not_awaited()
        spies.remember.assert_not_awaited()
        assert s.call_transcript().strip() == "" or "hunter" not in s.call_transcript()
        if said == "leave":
            leave.assert_awaited_once_with(2)

    asyncio.run(check())
