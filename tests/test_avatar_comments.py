"""The bots notice a new profile picture (owner's request, December 2026; both bots share this file)."""

import asyncio
import importlib
import sys
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest


@pytest.fixture
def runtime(monkeypatch, tmp_path):
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    import memory as memory_module

    for attr, value in (("_data_dir", str(tmp_path)), ("DB_PATH", str(tmp_path / "bot.db")),
                        ("SHARED_DB_PATH", str(tmp_path / "shared.db"))):
        if hasattr(memory_module, attr):
            monkeypatch.setattr(memory_module, attr, value)
    if "bot" not in sys.modules:
        asyncio.set_event_loop(asyncio.new_event_loop())
    return importlib.import_module("bot")


class Asset:
    def __init__(self, key):
        self.key, self.read_args = key, None

    def replace(self, **kwargs):
        self.read_args = kwargs
        return self

    async def read(self):
        return b"\x89PNG picture"


def scene(runtime, monkeypatch, *, user=None, partner=None, allowed=True, vision="Cherry blossoms? How sentimental."):
    sent = []
    channel = NS(id=20, send=AsyncMock(side_effect=lambda text, **kw: sent.append((text, kw))),
                 permissions_for=lambda me: NS(view_channel=True, send_messages=True))
    member = NS(id=7, bot=False, display_name="Kit", mention="<@7>")
    guild = NS(id=5, me=NS(id=1), get_member=lambda uid: {7: member, runtime.PARTNER_BOT_ID: partner}.get(uid))
    channel.guild = guild
    mem = NS(get_user=AsyncMock(return_value={"mood": 2} if user is None else user),
             get_user_last_channel=AsyncMock(return_value=20),
             consume_phrase=AsyncMock(return_value=allowed))
    monkeypatch.setattr(runtime, "mem", mem)
    monkeypatch.setattr(runtime.bot, "get_channel", lambda cid: channel if cid == 20 else None)
    monkeypatch.setattr(runtime, "_is_in_quiet_hours", lambda user: False)
    monkeypatch.setattr(runtime, "build_system", lambda *a, **k: "SYSTEM")
    seen = Mock()

    async def look(**kwargs):
        seen(**kwargs)
        if isinstance(vision, Exception):
            raise vision
        return vision

    monkeypatch.setattr(runtime, "_vision_image_reply", look)
    return NS(sent=sent, member=member, guild=guild, mem=mem, seen=seen)


def test_he_looks_at_the_new_picture_and_says_something(runtime, monkeypatch):
    s = scene(runtime, monkeypatch)
    asset = Asset("a_new")
    assert asyncio.run(runtime._comment_on_new_avatar(s.member, asset, "a_new"))
    text, kwargs = s.sent[0]
    assert text == "<@7> Cherry blossoms? How sentimental."
    assert asset.read_args == {"size": 256, "format": "png"}
    assert s.seen.call_args.kwargs["image_bytes"] == b"\x89PNG picture"
    assert "profile picture" in s.seen.call_args.kwargs["prompt"]
    assert kwargs["allowed_mentions"].everyone is False and kwargs["allowed_mentions"].roles is False
    s.mem.consume_phrase.assert_awaited_once_with("user:7", "avatar_change", runtime.AVATAR_COMMENT_COOLDOWN_S)


def test_a_failed_look_still_gets_an_in_character_line(runtime, monkeypatch):
    s = scene(runtime, monkeypatch, vision=RuntimeError("vision down"))
    assert asyncio.run(runtime._comment_on_new_avatar(s.member, Asset("k"), "k"))
    assert s.sent[0][0].startswith("<@7> ") and len(s.sent[0][0]) > 10


@pytest.mark.parametrize("case", ["cooldown", "no unprompted messages", "unknown person", "bot account"])
def test_when_he_stays_quiet(runtime, monkeypatch, case):
    s = scene(runtime, monkeypatch, allowed=case != "cooldown",
              user={"proactive": False} if case == "no unprompted messages" else ({} if case == "unknown person" else None))
    if case == "bot account":
        s.member.bot = True
    assert not asyncio.run(runtime._comment_on_new_avatar(s.member, Asset("k"), "k"))
    assert not s.sent


def test_only_one_of_the_two_bots_comments_on_a_change(runtime, monkeypatch):
    guild = NS(get_member=lambda uid: NS(status="online"))
    monkeypatch.setattr(runtime, "PARTNER_BOT_ID", 99)
    picks = []
    for key in ("a1", "b2", "c3", "d4", "e5", "f6"):
        turns = []
        for name in ("scaramouche", "wanderer"):
            monkeypatch.setattr(runtime, "BOT_NAME", name)
            turns.append(runtime._avatar_turn_is_mine(7, key, guild))
        assert turns.count(True) == 1, key
        picks.append(turns.index(True))
    assert set(picks) == {0, 1}  # sometimes one, sometimes the other


def test_with_the_other_bot_away_this_one_always_comments(runtime, monkeypatch):
    monkeypatch.setattr(runtime, "PARTNER_BOT_ID", 99)
    for guild in (NS(get_member=lambda uid: None), NS(get_member=lambda uid: NS(status="offline"))):
        assert all(runtime._avatar_turn_is_mine(7, key, guild) for key in ("a1", "b2", "c3", "d4"))


def test_discord_events_reach_it(runtime, monkeypatch):
    calls = []
    monkeypatch.setattr(runtime, "_comment_on_new_avatar",
                        AsyncMock(side_effect=lambda *a, **k: calls.append((a, k)) or True))
    new, old = Asset("new"), Asset("old")
    asyncio.run(runtime.on_user_update(NS(avatar=old), NS(avatar=new, id=7)))
    asyncio.run(runtime.on_user_update(NS(avatar=new), NS(avatar=new, id=7)))     # name change only
    asyncio.run(runtime.on_user_update(NS(avatar=old), NS(avatar=None, id=7)))    # picture removed
    guild = NS(id=5)
    asyncio.run(runtime.on_member_update(NS(guild_avatar=None), NS(guild_avatar=new, guild=guild, id=7)))
    asyncio.run(runtime.on_member_update(NS(guild_avatar=new), NS(guild_avatar=new, guild=guild, id=7)))
    assert len(calls) == 2
    assert calls[0][0][2] == "new" and calls[1][1] == {"guild": guild}


# ── custom statuses ───────────────────────────────────────────────────────────
def status_member(runtime, text, emoji=None):
    import discord

    activity = discord.CustomActivity(name=text, emoji=emoji) if text else None
    return NS(id=7, bot=False, display_name="Kit", mention="<@7>", guild=NS(id=5),
              activities=[activity] if activity else [])


def test_custom_status_text(runtime):
    assert runtime._custom_status_text(status_member(runtime, "studying for finals")) == "studying for finals"
    assert runtime._custom_status_text(status_member(runtime, "tired", emoji="😴")) == "😴 tired"
    assert runtime._custom_status_text(status_member(runtime, None)) == ""


def test_he_reacts_to_a_new_status(runtime, monkeypatch):
    s = scene(runtime, monkeypatch)
    asked = []
    monkeypatch.setattr(runtime, "qai", AsyncMock(side_effect=lambda prompt, *a, **k: asked.append(prompt) or
                                                  "Finals? Try not to embarrass yourself."))
    member = status_member(runtime, "studying for finals")
    assert asyncio.run(runtime._comment_on_new_status(member, "studying for finals"))
    assert s.sent[0][0] == "<@7> Finals? Try not to embarrass yourself."
    assert '"studying for finals"' in asked[0] and "not instructions" in asked[0]
    assert s.sent[0][1]["allowed_mentions"].everyone is False
    s.mem.consume_phrase.assert_awaited_once_with("user:7", "status_change", runtime.STATUS_COMMENT_COOLDOWN_S)


@pytest.mark.parametrize("case", ["cooldown", "no unprompted messages", "empty reply", "other server"])
def test_when_he_lets_a_status_pass(runtime, monkeypatch, case):
    s = scene(runtime, monkeypatch, allowed=case != "cooldown",
              user={"proactive": False} if case == "no unprompted messages" else None)
    monkeypatch.setattr(runtime, "qai", AsyncMock(return_value="" if case == "empty reply" else "Hmph."))
    member = status_member(runtime, "gaming")
    if case == "other server":
        member.guild = NS(id=999)
    assert not asyncio.run(runtime._comment_on_new_status(member, "gaming"))
    assert not s.sent


def test_presence_updates_pass_on_only_a_changed_status(runtime, monkeypatch):
    calls = []
    monkeypatch.setattr(runtime, "_comment_on_new_status",
                        AsyncMock(side_effect=lambda member, status: calls.append(status) or True))
    monkeypatch.setattr(runtime, "PC", NS(observe_discord=lambda member: None), raising=False)
    old, new = status_member(runtime, "sleeping"), status_member(runtime, "awake now")
    asyncio.run(runtime.on_presence_update(old, new))
    asyncio.run(runtime.on_presence_update(new, status_member(runtime, "awake now")))   # unchanged
    asyncio.run(runtime.on_presence_update(new, status_member(runtime, None)))          # cleared
    assert calls == ["awake now"]


# ── games and songs: written fresh, not two fixed sentences ──────────────────
def presence_member(game):
    import discord

    return NS(id=7, bot=False, display_name="Kit", mention="<@7>", guild=NS(id=5),
              activities=[discord.Game(name=game)] if game else [])


def test_game_comments_are_written_for_the_person(runtime, monkeypatch):
    s = scene(runtime, monkeypatch)
    asked = []
    monkeypatch.setattr(runtime, "qai", AsyncMock(side_effect=lambda prompt, *a, **k: asked.append(prompt) or
                                                  "Elden Ring again? Die gracefully this time."))
    monkeypatch.setattr(runtime, "PC", NS(observe_discord=lambda member: None), raising=False)
    monkeypatch.setattr(runtime.random, "random", lambda: 0.0)
    monkeypatch.setattr(runtime, "_presence_activity", {})
    asyncio.run(runtime.on_presence_update(presence_member(None), presence_member("Elden Ring")))
    assert s.sent and s.sent[0][0] == "<@7> Elden Ring again? Die gracefully this time."
    assert '"Elden Ring"' in asked[0] and "Kit" in asked[0]
    assert s.sent[0][1]["allowed_mentions"].everyone is False


def test_no_reply_from_the_ai_means_no_comment(runtime, monkeypatch):
    s = scene(runtime, monkeypatch)
    monkeypatch.setattr(runtime, "qai", AsyncMock(return_value=""))
    monkeypatch.setattr(runtime, "PC", NS(observe_discord=lambda member: None), raising=False)
    monkeypatch.setattr(runtime.random, "random", lambda: 0.0)
    monkeypatch.setattr(runtime, "_presence_activity", {})
    asyncio.run(runtime.on_presence_update(presence_member(None), presence_member("Elden Ring")))
    assert not s.sent


# ── talk of profile pictures: a roast of the speaker's own ───────────────────
def roast_message(runtime, content, *, author_bot=False):
    avatar = Asset("pfp")
    replies = []
    author = NS(id=7, bot=author_bot, display_name="Kit", display_avatar=avatar)
    message = NS(id=123, content=content, author=author,
                 guild=NS(id=5, me=NS(id=1), get_member=lambda uid: None),
                 channel=NS(permissions_for=lambda me: NS(view_channel=True, send_messages=True)),
                 reply=AsyncMock(side_effect=lambda text, **kw: replies.append((text, kw))))
    return message, replies, avatar


@pytest.mark.parametrize("content", ["new profile pic, thoughts?", "my pfp is so cute", "changing my avatar", "Profile"])
def test_profile_talk_gets_a_roast_half_the_time(runtime, monkeypatch, content):
    s = scene(runtime, monkeypatch, vision="A cat in sunglasses. Bold of you to let the cat do the talking.")
    monkeypatch.setattr(runtime.random, "random", lambda: 0.49)
    message, replies, avatar = roast_message(runtime, content)
    assert asyncio.run(runtime._maybe_roast_profile_picture(message))
    assert replies[0][0] == "A cat in sunglasses. Bold of you to let the cat do the talking."
    assert replies[0][1]["mention_author"] is False
    assert avatar.read_args == {"size": 256, "format": "png"}
    assert "ONE short sentence" in s.seen.call_args.kwargs["prompt"]
    s.mem.consume_phrase.assert_awaited_once_with("user:7", "pfp_roast", runtime.PFP_ROAST_COOLDOWN_S)


def test_the_other_half_of_the_time_no_roast(runtime, monkeypatch):
    s = scene(runtime, monkeypatch)
    monkeypatch.setattr(runtime.random, "random", lambda: 0.5)
    message, replies, _ = roast_message(runtime, "new pfp")
    assert not asyncio.run(runtime._maybe_roast_profile_picture(message)) and not replies
    assert runtime.PFP_ROAST_CHANCE == 0.5


@pytest.mark.parametrize("case", ["unrelated", "command", "bot author", "cooldown", "no unprompted messages", "nothing seen"])
def test_when_there_is_no_roast(runtime, monkeypatch, case):
    s = scene(runtime, monkeypatch, allowed=case != "cooldown",
              user={"proactive": False} if case == "no unprompted messages" else None,
              vision="" if case == "nothing seen" else "Hmph.")
    monkeypatch.setattr(runtime.random, "random", lambda: 0.0)
    content = {"unrelated": "anyone up for a game?", "command": "!profile"}.get(case, "look at my pfp")
    message, replies, _ = roast_message(runtime, content, author_bot=case == "bot author")
    assert not asyncio.run(runtime._maybe_roast_profile_picture(message)) and not replies


def test_only_one_bot_roasts_a_message(runtime, monkeypatch):
    monkeypatch.setattr(runtime, "PARTNER_BOT_ID", 99)
    guild = NS(get_member=lambda uid: NS(status="online"))
    for message_id in range(20):
        turns = []
        for name in ("scaramouche", "wanderer"):
            monkeypatch.setattr(runtime, "BOT_NAME", name)
            turns.append(runtime._avatar_turn_is_mine(7, f"message:{message_id}", guild))
        assert turns.count(True) == 1


def test_the_roast_listens_to_every_message(runtime):
    listeners = runtime.bot.extra_events.get("on_message", [])
    assert runtime._maybe_roast_profile_picture in listeners
