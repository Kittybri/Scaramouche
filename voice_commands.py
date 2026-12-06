"""Discoverable voice controls delegating to the existing session implementation."""
import asyncio
import contextlib
import functools
import json
import logging
import random
import re
from types import SimpleNamespace

import aiohttp
import discord

from discord import app_commands
from discord.ext import commands
from awareness_features import classify_safety
from interaction_policy import credential_disclosure
from voice_conversation.speech import read_body

log = logging.getLogger(__name__)
VOICE_HELP = (
    "Live voice: `!join [scaramouche|wanderer]` (alias `!listen`) or `/join`. "
    "End with `!leave [scaramouche|wanderer]`, `/leave`, or say 'Scara, leave voice channel'. "
    "A plain 'leave voice channel' asks both bots to leave. "
    "In the VC itself, natural requests work too: 'Scaramouche, leave the voice chat', 'Wanderer, leave the call'. "
    "If you are not in a VC, ask from its matching text channel; a server with only one accessible VC works too. Choose the bot's app for slash commands. "
    "You can also say 'Scara, join voice chat' or 'Wanderer, join the voice channel' "
    "in text or a short Discord voice note. "
    "Existing `!voice start`, `!voice stop` and `!voice diagnostics` still work."
)

def mentions_as_names(message, text, name, partner_id=0):
    """A Discord mention of either bot arrives as <@id>, not as a name: count it as saying that bot's name, so
    "@Scaramouche join voice channel" is a join request like "Scaramouche, join voice channel"."""
    me = getattr(getattr(getattr(message, "guild", None), "me", None), "id", None)
    partner = "wanderer" if name.lower() == "scaramouche" else "scaramouche"
    for user in getattr(message, "mentions", None) or ():
        uid = getattr(user, "id", None)
        said = name if uid and uid == me else partner if uid and uid == partner_id else None
        if said:
            text = re.sub(r"<@!?" + str(uid) + r">", said, text or "")
    return text


_BARE_INVITATION = (
    r"(?:(?:hey|ok|okay|so)\s+)?(?:please\s+)?(?:voice|vc)(?:\s+(?:voice|vc))*(?:\s+(?:the\s+)?(?:channel|chat|cahat|call))?"
    r"(?:\s+(?:please|pls|now|time))?"  # "voice voice channel": speech-to-text stutters
)


# A request asking HIM to come in, as the whole of what was said: "Scara, can you join voice chat?", "Scara, join
# us in vc please". Join words anywhere in a sentence used to be enough, so "Scara, can Pearl join voice chat?",
# "Scara, I asked Pearl to join voice chat" and "Scara, nobody wants you to join voice chat" brought him in too.
_JOIN_LEAD = r"(?:(?:hey|ok|okay|so|yo|oh)\s+)*(?:please\s+)?"
_JOIN_ASK = (
    _JOIN_LEAD
    + r"(?:(?:can|could|will|would)\s+(?:you|u)\s+(?:please\s+)?|you\s+should\s+|(?:i\s+)?want\s+you\s+to\s+"
    r"|i'd\s+like\s+you\s+to\s+|come\s+on\s+(?:and\s+)?|go\s+(?:and\s+)?)?"
    r"(?:join|hop\s+(?:in|into|on)|jump\s+(?:in|into|on)|come\s+(?:in|into|to|on|join|hop\s+in)|connect\s+to"
    r"|get\s+(?:in|into|on)|enter|start)"
    r"(?:\s+(?:us|me|in|on|to|into|the|our|my|this|a|your))*\s+"
)
_JOIN_MORE = r"(?:\s+(?:with\s+(?:me|us)|please|pls|now|again|real\s+quick|for\s+a\s+(?:bit|while|sec)))*"
_JOIN_REQUEST = _JOIN_ASK + r"(?:voice|vc)(?:\s+(?:voice|vc))*(?:\s+(?:channel|chat|cahat|call))?" + _JOIN_MORE
_JOIN_CALL_REQUEST = _JOIN_ASK + r"(?:channel|call)" + _JOIN_MORE  # from a voice channel: theirs
# What they say after the invitation may say why or what for ("and tell me what happened", "so we can talk",
# "because I have no one to talk to", "and don't forget to say hello"), but not take it back ("and no, I changed my
# mind", "and never mind", "and actually don't join"). Any negative word used to count as taking it back.
_TAKEN_BACK = re.compile(
    r"\b(?:never\s*mind|nvm|changed\s+my\s+mind|scratch\s+that|cancel\s+(?:it|that)|jk|just\s+kidding|i'm\s+kidding"
    r"|(?<!don't\s)(?<!dont\s)(?<!not\s)forget\s+(?:it|that|about\s+it)"
    r"|(?:don't|dont|do\s+not)\s+(?:join|come|bother|do\s+(?:it|that))"
    r"|(?:actually|wait)\s+(?:please\s+)?(?:no|nope|nah|don't|dont|do\s+not))\b"
    # or a bare no as all that follows: "and no", "so nah", "and don't, actually"
    r"|^(?:and|so)\s+(?:no|nope|nah|don't|dont|do\s+not)\b(?:\s+(?:actually|wait|thanks))?$"
    r"|\bplease\s+(?:don't|dont|do\s+not)$|^(?:don't|dont|do\s+not)$"
)


def _taken_back(then: str) -> bool:
    """Normalize pause punctuation before checking whether the trailing clause takes the invitation back."""
    cleaned = " ".join(re.sub(r"[.…—–\-!?]", " ", then or "").split())
    return bool(_TAKEN_BACK.search(cleaned))


@functools.cache
def _asking(names, invitation, then):
    """The invitation as the whole of what was said, with his name saying who is asked: opening it ("Scara, join vc",
    "Hey Scara, can you hop into voice chat?") or closing it ("Join voice chat, Scara"). A name only in what they go
    on to say is someone they talk about, not who they ask: "Join VC and tell Scara to come too", "Join VC so we can
    talk about Scaramouche". then: whether something may follow it (the group "then")."""
    name = "(?:" + "|".join(re.escape(alias) for alias in names) + ")"
    after = (r"(?:\s+(?P<then>(?:and|so|because|cause)\b.*))?" if then else "") + r"\s*[?!.]*"
    return (re.compile(_JOIN_LEAD + name + r"[?!.]*\s+(?:" + invitation + ")" + after),
            re.compile("(?:" + invitation + r")[\s?!.]+" + name + _JOIN_MORE + after))


def join_intent(text, name, in_voice=False):
    """Require a short direct request asking exactly this character to come in.

    in_voice: the person asking is in a voice channel, so "join (the) channel/call" can only mean theirs."""
    text = (text or "").lower().replace("’", "'").strip()
    if len(text) > 180 or len(text.split()) > 24 or text.startswith("!"):
        return False
    self_names = ("scaramouche", "scara", "balladeer") if name.lower() == "scaramouche" else ("wanderer", "hatguy", "hat guy")
    other_names = ("wanderer", "hatguy", "hat guy") if name.lower() == "scaramouche" else ("scaramouche", "scara", "balladeer")
    if any(re.search(r"\b" + re.escape(alias) + r"\b", text) for alias in other_names):
        return False
    text = " ".join(re.sub(r"[,:;]", " ", text).split())
    # Questions, refusals and remarks about the call ("Scara, how do I join voice chat?", "Scara, no voice chat
    # please", "Scara, your voice chat was fun") are not one of these invitations.
    invitations = [(_JOIN_REQUEST, True), (_BARE_INVITATION, False)]
    if in_voice:
        invitations.append((_JOIN_CALL_REQUEST, True))
    for invitation, then in invitations:
        for form in _asking(self_names, invitation, then):
            match = form.fullmatch(text)
            if match and not (then and _taken_back(match.group("then") or "")):
                return True
    return False


def leave_intent(text, name):
    """Recognize a short direct exit request, optionally aimed at one bot."""
    text = (text or "").lower().replace("’", "'").strip()
    if len(text) > 120 or len(text.split()) > 16 or text.startswith("!"):
        return False
    text = re.sub(r"[.!?]+$", "", text).strip()
    if re.search(r"\b(?:don't|dont|do not|never|why|how|what|who|whether|should i|can i)\b", text):
        return False
    self_names = ("scaramouche", "scara", "balladeer") if name.lower() == "scaramouche" else ("wanderer", "hatguy", "hat guy")
    other_names = ("wanderer", "hatguy", "hat guy") if name.lower() == "scaramouche" else ("scaramouche", "scara", "balladeer")
    if any(re.search(r"\b" + re.escape(alias) + r"\b", text) for alias in other_names):
        return False
    text = re.sub(r"^(?:hey|please)\s+", "", text)
    for alias in self_names:
        text = re.sub(r"^" + re.escape(alias) + r"\s*,?\s+", "", text)
    text = re.sub(r"^please\s+", "", text)
    return bool(re.fullmatch(
        r"(?:leave|exit|disconnect(?: from)?|get out of)\s+(?:the\s+)?"
        r"(?:voice|vc)(?:\s+(?:channel|chat|call))?(?:\s+(?:please|now))?"
        r"|stop\s+listening(?:\s+(?:please|now))?",
        text,
    ))


class VoiceCommands:
    def __init__(self, service):
        self.service = service
        self.bot = service.bot
        self.synced = False

    async def prefix(self, ctx, action, target=""):
        target = target.strip().lower()
        if target and target not in {
            "scaramouche", "scara", "balladeer", "wanderer", "hatguy", "hat-guy"
        }:
            await self.service.send(ctx, "Choose scaramouche or wanderer, or omit the name for both bots.")
            return
        await self.service.command(ctx, action + (" " + target if target else ""))

    async def _transcribe_note(self, attachment):
        if not self.service.stt_key or not attachment.is_voice_message():
            return ""
        if not attachment.duration or attachment.duration > 30 or not attachment.size or attachment.size > 2_000_000:
            return ""
        audio = await asyncio.wait_for(attachment.read(), 10)
        if not audio or len(audio) > 2_000_000:
            return ""
        form = aiohttp.FormData()
        form.add_field("file", audio, filename="voice-message.ogg", content_type="audio/ogg")
        form.add_field("model", "whisper-large-v3-turbo")
        form.add_field("response_format", "json")
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as client:
            async with client.post(
                "https://api.groq.com/openai/v1/audio/transcriptions",
                headers={"Authorization": "Bearer " + self.service.stt_key}, data=form,
            ) as response:
                if response.status != 200:
                    raise RuntimeError("voice_note_stt_http_failure")
                try:
                    raw = await read_body(response.content, 8192)
                except ValueError:
                    raise RuntimeError("voice_note_stt_response_too_large") from None
        transcript = json.loads(raw).get("text", "")
        return transcript.strip()[:300] if isinstance(transcript, str) else ""

    async def maybe_join(self, message, ctx):
        """Consume only a direct join request; normal messages keep their old route."""
        if not message.guild or message.author.bot:
            return False
        text = message.content or ""
        note = next((item for item in message.attachments if item.is_voice_message()), None)
        if note and not text.strip():
            if self.service.sessions.get(message.guild.id):
                return False
            try:
                text = await self._transcribe_note(note)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("voice note join transcription unavailable (%s)", type(exc).__name__)
                text = ""
            if not text:
                return False
        if credential_disclosure(text) or classify_safety(text).protective:
            return False
        text = mentions_as_names(message, text, self.service.name, getattr(self.service, "partner_id", 0))
        in_voice = getattr(getattr(message.author, "voice", None), "channel", None) is not None
        partner = "wanderer" if self.service.name.lower() == "scaramouche" else "scaramouche"
        if join_intent(text, partner, in_voice):
            return True  # Addressed to the other bot; do not answer it here.
        if not join_intent(text, self.service.name, in_voice):
            return False
        existing = self.service.sessions.get(message.guild.id)
        await self.service.command(ctx, "join")
        current = self.service.sessions.get(message.guild.id)
        if current and current is not existing and current.active:
            line = (
                "Fine. I'm here. Try to make this worth my time."
                if self.service.name.lower() == "scaramouche"
                else "Alright, I'm here. Go on."
            )
            await message.reply(line, mention_author=False, allowed_mentions=discord.AllowedMentions.none())
        return True

    async def maybe_leave(self, message, ctx):
        """A participant can ask the named bot, or both bots, to leave in text."""
        if not message.guild or message.author.bot:
            return False
        text = mentions_as_names(message, message.content or "", self.service.name, getattr(self.service, "partner_id", 0))
        partner = "wanderer" if self.service.name.lower() == "scaramouche" else "scaramouche"
        if not leave_intent(text, self.service.name):
            return leave_intent(text, partner)  # Partner-only request: stay silent.
        session = self.service.sessions.get(message.guild.id)
        if session:
            voice_channel = getattr(getattr(message.author, "voice", None), "channel", None)
            authorized = (
                message.author.id in {self.service.owner_id, getattr(session, "initiator", None)}
                or bool(getattr(getattr(message.author, "guild_permissions", None), "manage_guild", False))
                or bool(voice_channel and getattr(voice_channel, "id", None) == getattr(session, "channel_id", None))
            )
            if authorized and hasattr(message, "reply"):
                lines = (
                    ("Tch. I'm leaving. Try not to miss me.", "Fine. Enjoy the silence while it lasts.", "I've had enough of this room. Goodbye.")
                    if self.service.name.lower() == "scaramouche"
                    else ("I'm going. Try not to cause trouble without me.", "Fine. The room is yours.", "I'll leave. Don't get used to ordering me around.")
                )
                with contextlib.suppress(discord.HTTPException):
                    await message.reply(random.choice(lines), mention_author=False, allowed_mentions=discord.AllowedMentions.none())
            await self.service.command(ctx, "leave")
        return True

    async def slash(self, interaction, action):
        await interaction.response.defer(ephemeral=True)
        async def reply(text, **kwargs):
            kwargs.pop("mention_author", None)
            return await interaction.followup.send(text, ephemeral=True, **kwargs)
        ctx = SimpleNamespace(
            author=interaction.user, guild=interaction.guild,
            channel=interaction.channel, reply=reply,
        )
        try:
            await self.service.command(ctx, action)
        except Exception as exc:
            log.warning("voice control unavailable (%s)", type(exc).__name__)
            await reply("The voice control couldn't complete. Try again shortly.")

    async def ready(self):
        # Wanderer's on_ready already syncs its complete tree. A simultaneous
        # upsert can race that bulk sync and create duplicate Discord entries.
        if self.service.name.lower() == "wanderer":
            return
        if self.synced or not self.bot.application_id:
            return
        try:
            # Never bulk-sync a partial tree: preserve unrelated remote commands.
            for name in ("join", "leave"):
                command = self.bot.tree.get_command(name)
                await self.bot.http.upsert_global_command(
                    self.bot.application_id, command.to_dict(self.bot.tree)
                )
            self.synced = True
        except discord.HTTPException as exc:
            log.warning("voice command registration unavailable (%s)", type(exc).__name__)

    def install(self):
        async def join(ctx, *, target: str = ""):
            await self.prefix(ctx, "join", target)
        async def leave(ctx, *, target: str = ""):
            await self.prefix(ctx, "leave", target)
        self.bot.add_command(commands.Command(
            join, name="join", aliases=["listen"],
            help="Join a server voice channel. If you are not in one, use its matching text channel or the server's only accessible VC. Optional target: scaramouche or wanderer.",
        ))
        self.bot.add_command(commands.Command(
            leave, name="leave",
            help="End the live voice session (anyone in the VC, starter, or server manager). Optional bot name.",
        ))
        @self.bot.tree.command(name="join", description="Join a server voice channel and start live conversation.")
        @app_commands.guild_only()
        async def join_slash(interaction: discord.Interaction):
            await self.slash(interaction, "join")
        @self.bot.tree.command(name="leave", description="End this bot's live voice session.")
        @app_commands.guild_only()
        async def leave_slash(interaction: discord.Interaction):
            await self.slash(interaction, "leave")
        self.bot.add_listener(self.ready, "on_ready")
        return self

