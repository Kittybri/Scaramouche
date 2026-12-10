"""Thin integration with the existing character engine, memory and Fish VoiceState."""

from __future__ import annotations

import asyncio
import contextlib
import json
import io
import shutil
import random
import re
import time

import discord

from .receive import ReceiveBackend
from .session import Playback, Session, prepare_level_options
from .speech import GroqSTT, Limits


def _someone_speaking(session):
    """Real speech in progress (Segmenter.speaking: noise frames alone do not hold greetings back)."""
    speaking = getattr(session.segmenter, "speaking", None)
    return bool(speaking()) if callable(speaking) else bool(session.segmenter.users)


def _welcome(session, uid, greeted=True):
    """A newcomer (Session.welcome: they may answer without taking over the conversation); a minimal
    session object just gives them the focus, as before."""
    welcome = getattr(session, "welcome", None)
    if welcome:
        welcome(uid, greeted=greeted)
    else:
        session.focus, session.focus_until = uid, time.monotonic() + 90


class VoiceConversation:
    def __init__(
        self, bot, mem, name, respond, tts, stt_key, owner_id=0, on_spoken=None, partner_id=0,
        stt_backup_keys=(),
    ):
        self.bot, self.mem, self.name = bot, mem, name
        self.respond, self.tts, self.stt_key = respond, tts, stt_key
        self.owner_id = owner_id
        self.partner_id = partner_id
        # other configured Groq keys, tried when speech-to-text is rate limited on the first
        self.stt_backup_keys = tuple(key for key in stt_backup_keys if key)
        self.on_spoken = on_spoken
        self.sessions = {}
        # voice connections held from the moment they are made until leave(): a session that failed halfway
        # through starting used to lose its cleanup path and leave the connection behind
        self.clients = {}
        self.features = None
        # the bot's privacy deletion coordinator, once it exists: a reply still being made for someone whose data
        # is deleted meanwhile must not write it back (see respond and remember below)
        self.privacy = None
        self.lock = None
        self.greeting_tasks = {}
        self.arrivals_seen = {}

    def install(self):
        self.bot.add_listener(self.voice_state, "on_voice_state_update")
        self.bot.add_listener(self.channel_deleted, "on_guild_channel_delete")
        original = self.bot.close

        async def close():
            await self.close()
            await original()

        self.bot.close = close

    async def close(self):
        if self.features:
            await self.features.close()
        for gid in list(dict.fromkeys([*self.sessions, *self.clients])):  # also connections without a session
            await self.leave(gid)

    async def leave(self, gid, *, announce=True):
        tasks = [task for (guild_id, _), task in self.greeting_tasks.items() if guild_id == gid]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self.arrivals_seen.pop(gid, None)
        session = self.sessions.pop(gid, None)
        client = self.clients.pop(gid, None)
        if not session and client is not None:
            # connected, but the session was never made (its start was cancelled or failed before it)
            with contextlib.suppress(Exception):
                await client.disconnect(force=True)
            return
        if session:
            # safe at every stage of starting: the receiver may not have taken the connection yet
            vc = getattr(getattr(session, "backend", None), "vc", None) or client
            channel = getattr(vc, "channel", None)
            try:
                with contextlib.suppress(Exception):  # a half-started session may fail to stop cleanly
                    await session.stop()
            finally:
                if vc is not None:
                    with contextlib.suppress(Exception):
                        await vc.disconnect(force=True)
            if announce and channel is not None:
                with contextlib.suppress(Exception):
                    await channel.send(
                        "Live voice ended. Listening and temporary audio buffers cleared.",
                        allowed_mentions=discord.AllowedMentions.none(),
                    )

    async def spoken_leave(self, gid, session, uid):
        """Finish one in-character farewell before disconnecting the voice client."""
        if self.sessions.get(gid) is not session:
            return
        lines = (
            (
                "Tch. I've heard enough. Try surviving without me.",
                "Fine. I'll leave you to your charming company.",
                "I'm going. Don't make a scene over it.",
            )
            if self.name.lower() == "scaramouche"
            else (
                "I'm leaving. Try not to make a spectacle of it.",
                "Fine. You can have the room to yourself.",
                "I'll go. Don't mistake that for obedience.",
            )
        )
        try:
            await session.cancel_response()
            if session.active and uid in session.participants:
                if await session.submit(uid, "", reply=random.choice(lines)):
                    await asyncio.gather(session.response_task, return_exceptions=True)
                    # let the last words reach the listener before the voice connection closes
                    await asyncio.sleep(0.5)
        finally:
            if self.sessions.get(gid) is session:
                await self.leave(gid, announce=False)

    async def failed_leave(self, gid, session, category):
        """The session can no longer hear the channel: leave it and say so instead of sitting there deaf."""
        if self.sessions.get(gid) is not session:
            return
        channel = getattr(getattr(session.backend, "vc", None), "channel", None)
        await self.leave(gid, announce=False)
        if channel is not None:
            with contextlib.suppress(Exception):
                await channel.send(
                    "I stopped being able to hear this voice channel, so I left it. Use `!join` to bring me back.",
                    allowed_mentions=discord.AllowedMentions.none(),
                )

    async def voice_state(self, member, before, after):
        if self.features:
            # A social-feature DB failure must never prevent a participant's
            # departure or the foundation disconnecting a moved bot.
            with contextlib.suppress(Exception):
                await self.features.voice_state(member, before, after)
        session = self.sessions.get(member.guild.id)
        if not session:
            return
        if member.id == self.bot.user.id:
            if (
                getattr(after.channel, "id", None) != session.channel_id
                or after.deaf
                or after.self_deaf
            ):
                await self.leave(member.guild.id)
            return
        if member.bot:
            # Bots are never listeners. Revoking one would drain queued human
            # PCM in Session.consent(False), even though it was never enrolled.
            if (
                member.id == self.partner_id
                and getattr(before.channel, "id", None) != session.channel_id
                and getattr(after.channel, "id", None) == session.channel_id
            ):
                self.queue_partner_arrival(session, member)
            return
        if getattr(after.channel, "id", None) != session.channel_id:
            task = self.greeting_tasks.pop((member.guild.id, member.id), None)
            if task:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            # Only someone leaving this call is revoked: a mute or a move in another room is not about it (it
            # used to discard the queued audio of whoever was talking here).
            if (
                member.id in getattr(session, "participants", ())
                or getattr(before.channel, "id", None) == session.channel_id
            ):
                session.consent(member.id, False)
                await self.fill_open_places(session, member.guild)
        elif (
            not member.bot
            and getattr(before.channel, "id", None) != session.channel_id
        ):
            if await self.enroll(session, member, announce=True):
                _welcome(session, member.id, greeted=False)  # a window only once his greeting is delivered
                self.queue_greeting(session, member)

    async def fill_open_places(self, session, guild):
        """A full call lost someone: people already waiting in the channel are heard now (no greeting, they were
        already here). The fifth person used to stay unheard after a place opened."""
        channel = guild.get_channel(session.channel_id) if guild and hasattr(guild, "get_channel") else None
        for waiting in list(getattr(channel, "members", None) or ()):
            if len(getattr(session, "participants", ())) >= session.limits.participants:
                break
            if not waiting.bot and waiting.id not in session.participants:
                await self.enroll(session, waiting)

    async def forget_call_lines(self, uid):
        """Privacy deletion and !forget: what they said aloud leaves every live call transcript."""
        tasks = [
            self.greeting_tasks.pop(key)
            for key in list(self.greeting_tasks)
            if key[1] == uid
        ]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        for session in list(self.sessions.values()):
            # also speech of theirs still queued or being transcribed, so it cannot come back after the deletion
            forget = getattr(session, "forget_speaker", None) or getattr(session, "forget_lines", None)
            if forget:
                forget(uid)

    def queue_partner_arrival(self, session, member):
        key = (member.guild.id, member.id)
        if key in self.greeting_tasks:
            return
        privacy = self.privacy
        epochs = (
            {u: privacy.write_epoch(u) for u in list(session.participants)}
            if privacy
            else None
        )

        async def greet():
            try:
                deadline = time.monotonic() + 20
                while session.active and self.sessions.get(member.guild.id) is session:
                    if getattr(getattr(member.voice, "channel", None), "id", None) != session.channel_id:
                        return
                    if not session.busy() and not _someone_speaking(session) and session.jobs.empty():
                        uid = session.initiator if session.initiator in session.participants else next(iter(session.participants), None)
                        if uid is None:
                            return
                        uid_epoch = None
                        if privacy:
                            uid_epoch = epochs.get(uid)
                            if uid_epoch is None:
                                uid_epoch = privacy.write_epoch(uid)
                            elif privacy.write_epoch(uid) != uid_epoch:
                                return
                        if await self._deletion_pending(uid):
                            return
                        if (
                            not session.active
                            or self.sessions.get(member.guild.id) is not session
                            or getattr(getattr(member.voice, "channel", None), "id", None) != session.channel_id
                            or uid not in session.participants
                            or session.busy()
                            or (privacy and privacy.write_epoch(uid) != uid_epoch)
                        ):
                            return
                        lines = (
                            ("Wanderer just joined. There goes the peace.", "Oh, Wanderer is here. How unfortunate for everyone.")
                            if self.name.lower() == "scaramouche"
                            else ("Scaramouche just joined. Try not to encourage him.", "Scaramouche is here. I noticed.")
                        )
                        await session.submit(
                            uid,
                            "",
                            reply=random.choice(lines),
                            **({"privacy": uid_epoch} if uid_epoch is not None else {}),
                        )
                        return
                    if time.monotonic() >= deadline:
                        return
                    await asyncio.sleep(0.2)
            except asyncio.CancelledError:
                raise
            except Exception:
                session.decision("partner_arrival_greeting_failed", member.id)

        task = asyncio.create_task(greet())
        self.greeting_tasks[key] = task
        task.add_done_callback(
            lambda done: self.greeting_tasks.get(key) is done and self.greeting_tasks.pop(key, None)
        )

    async def enroll(self, session, member, *, announce=False):
        if member.bot or not session.active:
            return False
        if getattr(getattr(member.voice, "channel", None), "id", None) != session.channel_id:
            return False
        if member.id in session.participants:
            return False
        epoch = getattr(session, "epochs", {}).get(member.id, 0)
        if len(session.participants) >= session.limits.participants:
            return False
        # A leave/stop still invalidates enrollment, even though no notice or
        # per-user voice preference is required for live channel listening.
        if (
            not session.active
            or getattr(session, "epochs", {}).get(member.id, 0) != epoch
            or getattr(getattr(member.voice, "channel", None), "id", None) != session.channel_id
            or len(session.participants) >= session.limits.participants
        ):
            return False
        session.consent(member.id, True)
        return True

    async def _deletion_pending(self, uid):
        """Whether a privacy deletion for this person is running or left unfinished."""
        privacy = self.privacy
        return bool(privacy and (privacy.deleting(uid) or await privacy.is_pending(uid)))

    def queue_greeting(self, session, member):
        key = (member.guild.id, member.id)
        if key in self.greeting_tasks:
            return
        seen = self.arrivals_seen.setdefault(member.guild.id, {})
        returning = seen.get(member.id, 0) > 0
        seen[member.id] = min(255, seen.get(member.id, 0) + 1)
        if len(seen) > 128:
            seen.pop(next(iter(seen)))
        # An arrival is noticed even when he chooses not to comment on it.
        if random.random() < 0.5:
            return
        privacy = self.privacy
        epoch = privacy.write_epoch(member.id) if privacy else None

        async def greet():
            try:
                deadline = time.monotonic() + 20
                while session.active and member.id in session.participants:
                    if not session.busy() and not _someone_speaking(session) and session.jobs.empty():
                        if privacy and privacy.write_epoch(member.id) != epoch:
                            return
                        if await self._deletion_pending(member.id):
                            return
                        if (
                            not session.active
                            or member.id not in session.participants
                            or session.busy()
                            or (privacy and privacy.write_epoch(member.id) != epoch)
                        ):
                            return
                        name = re.sub(r"[@#\x00-\x1f]", "", member.display_name)[:60].strip() or "you"
                        if self.name.lower() == "scaramouche":
                            lines = (
                                [
                                    f"Look who came back. {name}, did you miss me already?",
                                    f"{name} again? You just left. What is it this time?",
                                    f"So {name} returned. Try making this entrance less disappointing.",
                                ]
                                if returning
                                else [
                                    f"Look who arrived. {name}, what do you want?",
                                    f"{name} has arrived. Try not to make me regret noticing.",
                                    f"Oh, {name}. Make your entrance worth the interruption.",
                                ]
                            )
                        else:
                            lines = (
                                [
                                    f"{name} came back. Changed your mind?",
                                    f"Look who returned. What do you want now, {name}?",
                                    f"{name} again. I suppose leaving didn't suit you.",
                                ]
                                if returning
                                else [
                                    f"Look who arrived. {name}, what brings you here?",
                                    f"{name} is here. Go on, say what you came to say.",
                                    f"Oh, {name}. I noticed.",
                                ]
                            )
                        submitted = time.monotonic()
                        if await session.submit(
                            member.id,
                            "",
                            reply=random.choice(lines),
                            **({"privacy": epoch} if epoch is not None else {}),
                        ):
                            # their short welcome opens once the greeting has been heard: a greeting that never
                            # played used to open it anyway
                            task = getattr(session, "response_task", None)
                            if task is not None:
                                await asyncio.wait({task}, timeout=60)  # leaves his reply running if this stops
                            if getattr(session, "delivered_at", {}).get(member.id, 0) >= submitted:
                                _welcome(session, member.id)
                        return
                    if time.monotonic() >= deadline:
                        return
                    await asyncio.sleep(0.2)
            except asyncio.CancelledError:
                raise
            except Exception:
                session.decision("arrival_greeting_failed", member.id)

        task = asyncio.create_task(greet())
        self.greeting_tasks[key] = task
        task.add_done_callback(
            lambda done: self.greeting_tasks.get(key) is done and self.greeting_tasks.pop(key, None)
        )

    async def channel_deleted(self, channel):
        session = self.sessions.get(channel.guild.id)
        if session and session.channel_id == channel.id:
            await self.leave(channel.guild.id)

    async def send(self, ctx, text):
        await ctx.reply(
            text, mention_author=False, allowed_mentions=discord.AllowedMentions.none()
        )

    async def status(self, ctx):
        session = self.sessions.get(ctx.guild.id) if ctx.guild else None
        if not session:
            await self.send(
                ctx,
                "Live voice: inactive. Join a server VC, then ask me to join or use `!voice start`. "
                "Listening is automatic for humans in the VC.",
            )
            return
        info = session.status()
        await self.send(
            ctx,
            f"Live voice: {info['state']}; listening={info['listening']}; "
            f"receive speech verified={info['receive_proven']} (connection alone is not proof). "
            f"Targeting={info['mode']}; interruption={info['interrupt']}; "
            f"participants={info['participants']}; queued utterances={info['pending_audio']}. "
            + "Automatic listening; end session: `!voice stop`.",
        )

    async def command(self, ctx, message):
        value = (message or "").strip().lower()
        if value in {"diag", "diagnostic", "diagontics", "diagonstics"}:
            value = "diagnostics"
        parts = value.split()
        # Both character bots intentionally expose the same !voice command.  An
        # unqualified start/stop keeps the existing shared behavior, while an
        # explicit character suffix lets operators isolate one bot without
        # taking the partner service offline.
        if len(parts) == 2 and parts[0] in {"start", "join", "stop", "leave"}:
            aliases = {
                "scaramouche": {"scaramouche", "scara", "balladeer"},
                "wanderer": {"wanderer", "hatguy", "hat-guy"},
            }
            target = parts[1]
            known_targets = set().union(*aliases.values())
            if target in known_targets:
                if target not in aliases.get(self.name.lower(), {self.name.lower()}):
                    return True
                parts = parts[:1]
                value = parts[0]
        # Preserve the old emergency stop gesture, but it now ends the whole
        # live session instead of changing a persistent per-person VC setting.
        if value == "off" and ctx.guild and self.sessions.get(ctx.guild.id):
            parts = ["stop"]
            value = "stop"
        if value == "status":
            # Add diagnostics, then allow the legacy voice-note status to run.
            await self.status(ctx)
            return False
        if not parts or parts[0] not in {
            "start",
            "join",
            "stop",
            "leave",
            "mode",
            "interrupt",
            "diagnostics",
            "session",
        }:
            return False
        if value in {"session", "session status"}:
            await self.status(ctx)
            return True
        if not ctx.guild:
            await self.send(ctx, "Live voice controls require a server voice channel.")
            return True
        # Serialize session controls; no duplicate sessions on concurrent joins.
        if self.lock is None:
            self.lock = asyncio.Lock()
        async with self.lock:
            await self.handle(ctx, parts)
        return True

    def remote_room(self, ctx):
        """The voice channel a request from outside voice means: one he can use and the person asking could join
        themselves (a request must not send him into a room they cannot see), named like the text channel or the
        only such room. None if that is not clear."""
        candidates = []
        for vc in getattr(ctx.guild, "voice_channels", ()):
            permissions = vc.permissions_for(ctx.guild.me)
            theirs = vc.permissions_for(ctx.author)
            if (
                permissions.view_channel and permissions.connect and permissions.speak
                and theirs.view_channel and theirs.connect
            ):
                candidates.append(vc)
        text_name = getattr(getattr(ctx, "channel", None), "name", "").casefold()
        matching = [vc for vc in candidates if vc.name.casefold() == text_name]
        if len(matching) == 1:
            return matching[0]
        return candidates[0] if len(candidates) == 1 else None

    async def handle(self, ctx, parts):
        action = parts[0]
        session = self.sessions.get(ctx.guild.id)
        channel = getattr(getattr(ctx.author, "voice", None), "channel", None)
        if action in {"start", "join"} and channel is None:
            channel = self.remote_room(ctx)
        admin = bool(
            ctx.author.id == self.owner_id or ctx.author.guild_permissions.manage_guild
        )
        if action in {"stop", "leave"}:
            in_session_channel = bool(channel and session and channel.id == session.channel_id)
            if not session:
                await self.send(ctx, "I'm not in a voice channel right now.")
            elif admin or ctx.author.id == session.initiator or in_session_channel:
                await self.leave(ctx.guild.id)
                await self.send(
                    ctx,
                    "Live voice ended; ephemeral audio and temporary speaker state cleared.",
                )
            else:
                await self.send(
                    ctx,
                    "Anyone in my current VC, the session starter, or a server manager can ask me to leave.",
                )
            return
        if action == "diagnostics":
            if ctx.author.id != self.owner_id:
                await self.send(ctx, "Detailed voice diagnostics are owner-only.")
                return
            result = session.status() if session else {"state": "IDLE"}
            if self.features:
                result["advanced_features"] = {
                    "maintenance_error_seen": self.features.reported_error,
                    "pending_duo_turns": len(self.features.duo_pending),
                    "mockingbird_mode": getattr(
                        getattr(session, "feature_router", None), "mock_mode", "OFF"
                    ),
                }
            if session:
                result["events"] = list(session.events)[-16:]
                from .personality import priority_status

                result["priority_speaker"] = priority_status(
                    getattr(
                        getattr(getattr(session, "backend", None), "vc", None),
                        "channel",
                        None,
                    ),
                    ctx.guild.me,
                )
            with contextlib.suppress(discord.HTTPException):
                await ctx.author.send(
                    "Sanitized voice diagnostics; no transcript or raw audio.",
                    file=discord.File(
                        io.BytesIO(json.dumps(result, indent=2).encode()),
                        filename="voice-health.json",
                    ),
                )
            return
        if not channel:
            await self.send(
                ctx,
                "I need an unambiguous voice channel here. Join one yourself or ask from a text channel with the same name.",
            )
            return
        if action in {"start", "join"}:
            if session or ctx.guild.voice_client or len(self.sessions) >= 2:
                await self.send(
                    ctx,
                    "A voice connection/session already exists, or the session limit is reached. End it before starting another.",
                )
                return
            permissions = channel.permissions_for(ctx.guild.me)
            if (
                not permissions.connect
                or not permissions.speak
                or not permissions.view_channel
            ):
                await self.send(
                    ctx, "I need View Channel, Connect and Speak in that VC."
                )
                return
            if not self.stt_key or not shutil.which("ffmpeg"):
                await self.send(
                    ctx,
                    "Live voice needs Groq STT credentials and FFmpeg configured on the host.",
                )
                return
            def received_privacy(uid):
                # read on the receive thread for each frame: plain counters, no await, no lock
                privacy = self.privacy
                return (privacy.write_epoch(uid), bool(privacy.deleting(uid))) if privacy else None

            backend = ReceiveBackend(
                lambda: session.participants if session else frozenset(),
                privacy_state=received_privacy,
            )
            vc = None
            try:
                client_class = backend.client_class()
                vc = await channel.connect(cls=client_class, self_deaf=False)
                self.clients[ctx.guild.id] = vc
                await prepare_level_options()  # the one-time FFmpeg check, off the event loop

                async def respond(
                    uid, text, extra, *, still=None, on_contributors=None, transcript=None, voice_length=None,
                ):
                    if still is None:
                        spk_epoch = session.epochs[uid]
                        still = lambda: (
                            session.active
                            and uid in session.participants
                            and session.epochs[uid] == spk_epoch
                        )
                    if not still():
                        return ""
                    privacy = self.privacy
                    if not privacy:
                        return await make_reply(
                            uid, text, extra, None, still=still, on_contributors=on_contributors,
                            transcript=transcript, voice_length=voice_length,
                        )
                    epoch = privacy.write_epoch(uid)
                    # Making this reply counts as one write for their deletion, as answering a text message does:
                    # a deletion that starts meanwhile waits for it, or deletes again once it is done. Held up in
                    # upsert_user, a reply used to make their account again after the deletion had finished.
                    async with privacy.writes(uid, epoch) as admitted:
                        if not admitted or not still() or await privacy.is_pending(uid) or not still():
                            # as in text chat: while their deletion is unfinished nothing new is made or saved for them
                            return ""
                        return await make_reply(
                            uid, text, extra, epoch, still=still, on_contributors=on_contributors,
                            transcript=transcript, voice_length=voice_length,
                        )

                async def make_reply(
                    uid, text, extra, epoch, *, still=None, on_contributors=None, transcript=None, voice_length=None,
                ):
                    privacy = self.privacy
                    member = ctx.guild.get_member(uid)
                    if not member or uid not in session.participants or (still is not None and not still()):
                        return ""
                    await self.mem.upsert_user(uid, str(member), member.display_name)
                    user = await self.mem.get_user(uid) or {}
                    if not session.active or uid not in session.participants or (still is not None and not still()):
                        return ""
                    if privacy and (privacy.deleting(uid) or privacy.write_epoch(uid) != epoch):
                        return ""  # deleted meanwhile: their words no longer go on to the reply generator
                    # The session marks a live voice reply (its length, and what was said aloud in the call): the
                    # reply pipeline then answers as speech instead of as a text-chat message.
                    voice_call = None
                    transcript_guard = None
                    created_digests = set()
                    try:
                        # The session passes the reply length and the call transcript as arguments; nothing is
                        # searched for in extra, which can hold names and speech.
                        if voice_length in {"short", "long", "story"}:
                            transcript_text = transcript or ""
                            if transcript_text:
                                if (
                                    not session.active
                                    or uid not in session.participants
                                    or (still is not None and not still())
                                ):
                                    return ""
                                digest = session._transcript_digest(transcript_text)
                                snap_info = session._transcript_snapshots.get(digest)
                                if snap_info is not None:
                                    created_digests.add(digest)
                                    contributors = snap_info["contributors"]
                                    if not session._contributors_current(contributors):
                                        transcript_text, contributors = session.call_transcript_snapshot(
                                            answering=(uid, text)
                                        )
                                        if transcript_text:
                                            created_digests.add(session._transcript_digest(transcript_text))
                                else:
                                    transcript_text, contributors = session.call_transcript_snapshot(
                                        answering=(uid, text)
                                    )
                                    if transcript_text:
                                        created_digests.add(session._transcript_digest(transcript_text))
                                if on_contributors is not None:
                                    on_contributors(contributors)
                                state = {"contributors": contributors}

                                def _contributors_ok():
                                    return session._contributors_current(state["contributors"])

                                def _rebuild_transcript():
                                    if (
                                        not session.active
                                        or uid not in session.participants
                                        or (still is not None and not still())
                                    ):
                                        return None
                                    rebuilt, fresh = session.call_transcript_snapshot(answering=(uid, text))
                                    if rebuilt:
                                        created_digests.add(session._transcript_digest(rebuilt))
                                    state["contributors"] = fresh
                                    if on_contributors is not None:
                                        on_contributors(fresh)
                                    return rebuilt

                                transcript_guard = (_contributors_ok, _rebuild_transcript)
                            elif on_contributors is not None:
                                on_contributors({})
                            voice_call = {"length": voice_length, "transcript": transcript_text}
                            extra = " ".join((extra or "").split())
                        reply = await self.respond(
                            uid,
                            channel.id,
                            text,
                            user,
                            member.display_name,
                            member.mention,
                            extra_context=extra,
                            is_owner=uid == self.owner_id,
                            channel_obj=channel,
                            is_dm=False,
                            defer_delivery=True,
                            **({"voice_call": voice_call} if voice_call else {}),
                            **({"privacy_epoch": epoch} if privacy else {}),
                            **({"transcript_guard": transcript_guard} if transcript_guard else {}),
                            **({"still": still} if still is not None else {}),
                        )
                        if still is not None and not still():
                            return ""
                        if privacy and (privacy.deleting(uid) or privacy.write_epoch(uid) != epoch):
                            return ""
                        if transcript_guard is not None and not transcript_guard[0]():
                            return ""
                        return reply
                    finally:
                        for digest in created_digests:
                            session._drop_transcript_snapshot(digest)

                async def synthesize(uid, text, *, still=None):
                    privacy = self.privacy
                    # The session calls this only while the answer it voices is current, their deletion epoch
                    # included (checked once the voice provider was free), so this is the epoch the answer began at.
                    epoch = privacy.write_epoch(uid) if privacy else None
                    if still is not None and not still():
                        return None
                    # read only: voicing a line never makes their profile (paused here while their deletion
                    # finished, it made their preferences row again)
                    user = await self.mem.get_user(uid, read_only=True) or {}
                    if still is not None and not still():
                        return None
                    if privacy and (privacy.deleting(uid) or privacy.write_epoch(uid) != epoch):
                        return None  # their deletion started meanwhile: nothing more is voiced for them

                    def tts_still():
                        if still is not None and not still():
                            return False
                        if privacy and (privacy.deleting(uid) or privacy.write_epoch(uid) != epoch):
                            return False
                        return True

                    return await self.tts(
                        text, user.get("mood", 0), user, voice_key=uid,
                        **({"still": tts_still} if (privacy or still is not None) else {}),
                    )

                async def mood_of(uid):
                    user = await self.mem.get_user(uid, read_only=True) or {}
                    return user.get("mood", 0)

                async def save_spoken(uid, text):
                    await self.mem.add_message(
                        uid, channel.id, "assistant", "[voice spoken] " + text
                    )
                    if self.on_spoken:
                        await self.on_spoken(uid, text)

                async def remember(uid, text, *, privacy_epoch=None, still=None):
                    if still is not None and not still():
                        return
                    if not self.privacy:
                        await save_spoken(uid, text)
                        return
                    epoch = self.privacy.write_epoch(uid) if privacy_epoch is None else privacy_epoch
                    async with self.privacy.writes(uid, epoch) as may_write:
                        if not may_write:
                            return
                        if still is not None and not still():
                            return
                        if await self.privacy.is_pending(uid):
                            return
                        if still is not None and not still():
                            return
                        if self.privacy.deleting(uid) or self.privacy.write_epoch(uid) != epoch:
                            return
                        await save_spoken(uid, text)

                async def notify(category):
                    await channel.send(
                        "Live voice needs attention; text and ordinary voice notes remain available. Try `!voice status`, then stop/start after checking setup.",
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                    if self.owner_id:
                        owner = self.bot.get_user(
                            self.owner_id
                        ) or await self.bot.fetch_user(self.owner_id)
                        await owner.send(
                            f"{self.name}: voice diagnostic `{category}` in channel {channel.id}. No transcript/audio attached."
                        )

                session = Session(
                    channel_id=channel.id,
                    initiator=ctx.author.id,
                    name=self.name,
                    backend=backend,
                    stt=GroqSTT(self.stt_key, self.stt_backup_keys),
                    playback=Playback(vc),
                    respond=respond,
                    synthesize=synthesize,
                    remember=remember,
                    notify=notify,
                    on_spoken_leave=lambda uid: self.spoken_leave(ctx.guild.id, session, uid),
                    on_failed=lambda category: self.failed_leave(ctx.guild.id, session, category),
                    mood_of=mood_of,
                    privacy_epoch=lambda uid: self.privacy.write_epoch(uid) if self.privacy else 0,
                    deletion_pending=self._deletion_pending,
                    privacy=lambda: self.privacy,
                    name_of=lambda uid: getattr(ctx.guild.get_member(uid), "display_name", ""),
                    limits=Limits.from_env(),
                )
                if getattr(getattr(getattr(ctx.author, "voice", None), "channel", None), "id", None) == channel.id:
                    session.consent(ctx.author.id, True)
                self.sessions[ctx.guild.id] = session
                if self.features:
                    self.features.attach(session, ctx.guild.id)
                await backend.start(vc)
                await session.start()
                for member in getattr(channel, "members", ()):
                    await self.enroll(session, member)
                    if not member.bot and member.id in session.participants:
                        self.arrivals_seen.setdefault(ctx.guild.id, {})[
                            member.id
                        ] = 1
                if session.participants and session.focus not in session.participants:
                    session.focus, session.focus_until = next(iter(session.participants)), time.monotonic() + 90
                await self.status(ctx)
            except asyncio.CancelledError:
                # cancelled halfway through starting (the command, or the bot shutting down): ordinary failures
                # were cleaned up below, but a cancellation left the connection behind with no session to end it
                await asyncio.shield(self.leave(ctx.guild.id, announce=False))
                raise
            except Exception:
                if session:
                    await self.leave(ctx.guild.id)
                elif vc:
                    self.clients.pop(ctx.guild.id, None)
                    await vc.disconnect(force=True)
                await self.send(
                    ctx,
                    "Live voice could not start. Check the pinned receive dependencies, Opus/FFmpeg, DAVE and permissions. Text and voice notes are unaffected.",
                )
            return
        if not session or not session.active or not channel or channel.id != session.channel_id:
            await self.send(
                ctx, "Start a session in your current server VC first: `!voice start`."
            )
            return
        if (
            action == "interrupt"
            and len(parts) == 3
            and parts[1] == "me"
            and parts[2].upper() in {"OFF", "KEYWORD", "NATURAL"}
        ):
            if ctx.author.id in session.participants:
                session.user_interrupt[ctx.author.id] = parts[2].upper()
                await self.send(
                    ctx,
                    "Your interruption preference is "
                    + parts[2].upper()
                    + " for this session.",
                )
            return
        if not (admin or ctx.author.id == session.initiator):
            await self.send(
                ctx, "Session-wide settings require its initiator or a server manager."
            )
            return
        if (
            action == "mode"
            and len(parts) == 2
            and parts[1].upper() in {"DIRECT_ONLY", "CONVERSATION", "ACTIVE_ROOM"}
        ):
            session.mode = parts[1].upper()
        elif (
            action == "interrupt"
            and len(parts) == 2
            and parts[1].upper() in {"OFF", "KEYWORD", "NATURAL"}
        ):
            session.interrupt_mode = parts[1].upper()
        else:
            await self.send(
                ctx,
                "Controls: `start`, `stop`, `mode direct_only/conversation/active_room`, `interrupt off/keyword/natural`, `interrupt me off/keyword/natural`, `status`, `diagnostics`. Prefix each with `!voice `.",
            )
            return
        await self.status(ctx)
