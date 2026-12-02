"""Text join/leave requests that name the bot with a Discord mention, or say "join channel" from a voice channel."""

import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from voice_commands import join_intent, leave_intent, mentions_as_names

BOT_ID, PARTNER_ID = 111, 222


def message(content, *, mentions=(), in_voice=True):
    channel = NS(id=10)
    return NS(content=content, guild=NS(id=5, me=NS(id=BOT_ID)), mentions=[NS(id=i) for i in mentions],
              author=NS(id=2, bot=False, voice=NS(channel=channel) if in_voice else None),
              attachments=[], reply=AsyncMock())


@pytest.mark.parametrize("name", ["scaramouche", "wanderer"])
def test_a_mention_counts_as_the_name(name):
    partner = "wanderer" if name == "scaramouche" else "scaramouche"
    m = message(f"<@{BOT_ID}> join voice channel", mentions=[BOT_ID])
    assert mentions_as_names(m, m.content, name, PARTNER_ID) == f"{name} join voice channel"
    m = message(f"<@!{PARTNER_ID}> leave the vc", mentions=[PARTNER_ID])
    assert mentions_as_names(m, m.content, name, PARTNER_ID) == f"{partner} leave the vc"


def test_join_channel_counts_only_from_a_voice_channel():
    assert join_intent("scaramouche join channel", "scaramouche", in_voice=True)
    assert join_intent("Scaramouche, hop in the call", "scaramouche", in_voice=True)
    assert not join_intent("scaramouche join channel", "scaramouche", in_voice=False)
    for text in ("Scaramouche, come at me", "Scaramouche, how do I join a channel?", "Wanderer, join channel"):
        assert not join_intent(text, "scaramouche", in_voice=True), text


def _controller(name):
    from test_voice_commands import setup

    bot, service, controller = setup(name)
    service.partner_id = PARTNER_ID

    async def command(ctx, action):
        if action == "join":
            service.sessions[5] = NS(active=True)
        else:
            service.sessions.pop(5, None)

    service.command = AsyncMock(side_effect=command)
    return bot, service, controller


@pytest.mark.parametrize("content,mentions", [
    (f"<@{BOT_ID}> join voice channel", [BOT_ID]),     # exactly what failed in the server
    ("scaramouche join channel", []),
])
def test_he_joins_from_the_requests_that_used_to_fail(content, mentions):
    async def run():
        bot, service, controller = _controller("scaramouche")
        m = message(content, mentions=mentions)
        assert await controller.maybe_join(m, NS(author=m.author, guild=m.guild, reply=AsyncMock()))
        service.command.assert_awaited_once()
        assert service.command.await_args.args[1] == "join"
        await bot.close()

    asyncio.run(run())


def test_a_mention_of_the_other_bot_is_left_to_it():
    async def run():
        bot, service, controller = _controller("scaramouche")
        m = message(f"<@{PARTNER_ID}> join voice channel", mentions=[PARTNER_ID])
        assert await controller.maybe_join(m, NS(author=m.author, guild=m.guild, reply=AsyncMock()))
        service.command.assert_not_awaited()      # consumed silently: the partner answers it
        await bot.close()

    asyncio.run(run())


def test_leave_by_mention():
    async def run():
        bot, service, controller = _controller("scaramouche")
        service.sessions[5] = NS(active=True, initiator=2, channel_id=10)
        m = message(f"<@{BOT_ID}> leave the vc", mentions=[BOT_ID])
        assert await controller.maybe_leave(m, NS(author=m.author, guild=m.guild, reply=AsyncMock()))
        service.command.assert_awaited_once()
        assert service.command.await_args.args[1] == "leave"
        await bot.close()

    asyncio.run(run())
