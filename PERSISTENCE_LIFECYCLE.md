# Persistence lifecycle

This document describes the storage lifecycle shared by the Scaramouche runtime. It is operational documentation, not a promise that every transient interaction is retained.

## Database scopes and migrations

`Memory` owns two independent SQLite scopes:

- **local** (`scaramouche.db` by default): users, messages, preferences, scenes, reminders, trivia, relationship memory, and the privacy-deletion ledger;
- **shared** (`shared_state.db` by default): cross-bot users, duo sessions, cooldowns, milestones, and the Scaramouche/Wanderer relationship.

Each file has its own rows in `schema_migrations(scope, version, name, applied_at)`. The current versions are local **3** and shared **1**. Ordered migration definitions live in `db_migrations.py`; new schema changes must be appended, never inserted or renumbered.

Older deployed databases do not have migration metadata. Initialization creates the metadata table, introspects the existing allowlisted columns, adds only columns that are absent, and then records the compatible version. It does not recreate tables, truncate rows, or reset relationship values. An empty database first receives the normal base schema and then follows the same migration path. Standalone chaos and voice recovery components use the same centralized preference-column definition when they start before `Memory.init`; the next full initialization records the formal versions.

Every migration runs as `BEGIN IMMEDIATE -> schema change -> version record -> COMMIT`. A cancellation or failure rolls the migration back, so an unapplied version can be retried on the next startup. The migration runner rechecks each version after acquiring the write lock. SQLite busy timeouts, bounded WAL-negotiation retries, and the version primary key allow Scaramouche and Wanderer to initialize a shared file concurrently without duplicate records.

`!persistence` is owner-only and reports local/shared current versions, pending versions, migration error categories, pending privacy jobs, and cache entry counts. It never prints database contents.

## Privacy deletion saga

The full reset crosses databases and services, so it cannot be one atomic SQL transaction. `PrivacyDeletionCoordinator` records an opaque job ID and completion markers in `privacy_deletion_jobs`. It stores no username, conversation excerpt, face data, prompt, or deleted content.

Required stages, in order, are:

1. bot-local memory;
2. shared user memory;
3. persistent-world and Grudge Journal user records;
4. face templates and consent generation;
5. user-scoped self-model records;
6. server-chaos preferences and active participation;
7. voice-social records and active VC participation;
8. per-user ephemeral runtime entries;
9. companion/PC deletion, when applicable to the owner.

Each stage is idempotent and checkpointed only after success. A failure produces `RETRYABLE`, retains completed stage names, and does not claim that deletion finished. Repeating the existing reset confirmation resumes the same job and skips completed stages, including after restart. No aggressive remote retry loop is used. Completed ledger rows contain only minimal audit metadata and are pruned after 30 days.

A deletion still waiting after 5 seconds for a save of the user's that was already under way deletes what is there at once, but records no stage as done, since that save may still land, and stays `RETRYABLE` with `writes_in_progress`. Deletions for the same person are serialized with a per-user lock (other users run concurrently). It runs again by itself, every stage, as soon as the last such save has ended, without creating a new job if the request already completed; after a restart before then, the reset confirmation runs it again.

While a deletion is running or pending, the user's messages are refused except the whole wipe (`!forget`, or `!forget all`, `everything` or `me`), which runs it again, and the owner's `!persistence`. Forgetting a single topic is refused too, since it sets up their profile first. In live voice calls, queued arrival greetings are cancelled on `forget_call_lines` and both human and partner arrival greetings recheck their captured write epoch and pending status before submission; from the first captured audio frame of a segment, the segmenter and session record the speaker's privacy write epoch and mark the segment if a deletion of that speaker is running on any frame fed into it, carrying both onto the `Utterance` and into `enqueue` (without overwriting them) alongside its session speaker epoch, and carrying one shared `still` callback across STT (including 429 backup-key rotation and continuation audio), feature routing, and reply/synthesis/playback/spoken-memory saves (`remember`). Speech captured during a running deletion or whose privacy epoch changed since its first frame is discarded before entering the call transcript or features even if the deletion finishes during the 600 ms silence gap before `enqueue` or during transcription (spoken leave/stop still work). Call transcript metadata in `_transcript_snapshots` stores no spoken text (only contributor epochs, the answering uid, and oldest line timestamp, keyed by the transcript's SHA-256 digest, purged on `forget_lines`/`forget_speaker`, dropped on `prune_call_log` expiry, and dropped when the reply finishes). A pending or in-flight reply for another speaker rebuilds the transcript without a deleted contributor's lines—also when a snapshot lookup misses in `make_reply`—or withdraws fail-closed if the session stopped, the speaker left, or rebuilding is impossible; after generation returns, and again before synthesis (including inside TTS workers), before each piece plays, and before `note_line`, `remember`, and `bot_spoken`, the session checks that every contributor of the **final** transcript actually used by generation is still current and discards the answer fail-closed if not. Voice replies also forward the requester's session speaker-epoch validity callback through `make_reply` into `get_response`, so `!forget <topic>` (`forget_call_lines`) during a voice reply suppresses provider calls and SQLite writes as well as playback. The session rechecks session/speaker/privacy epochs immediately after the pending-deletion lookup and after `feature_router.permit` (failing closed on database errors and leaving after 3 consecutive lookup failures), voice feature handling runs inside `privacy.writes(uid, epoch)` with `still` checking session active, participant membership, speaker epoch, revocations, and privacy epoch before `SocialStore.remember`, `duo_output`, and Mockingbird's `last` cache writes (covering `!forget <topic>` and consent revocation as well as full wipes), and voicing a line reads their profile without making their preferences row. Replies already in flight recheck the user's privacy epoch (via `_still_for_interaction`, combined with any caller `still` callback) before web search and before every search-provider fallback, provider endpoint retry, URL/DNS resolution, and page-fetch request or redirect hop, before and after every AI attempt (including draft retries and API-key rotations), inside pre-response (`_handle_pre_response_ownership` summaries, milestones, and greetings), media vision (`_handle_image_media`, `_handle_video_media`, `_vision_image_reply`), special-trigger (`_handle_special_trigger`), `!tedtalk` follow-up (`_handle_tedtalk_followup`), and post-response AI checks (`qai`, `maybe_react`, `_maybe_food_comment`) after awaits and inside worker threads (saving summaries, greetings, follow-up messages, and mood changes only inside `PRIVACY_DELETION.writes(user_id, epoch)`), before phrase-cooldown writes, inside both Fish and Google TTS blocking worker threads right before external requests, immediately before Discord voice-note uploads (`send_voice`, without text fallback when withdrawn) and before external DM `HOME.roommate` / `troll.after_reply` side effects in `_deliver_normal_reply`, and across every command calling `get_response` (`!voice`, `!search`, `!solve`, `!lore`, `!translate`, `!spar`, `!confess`, `!therapy`, `!dm`, duo commands, `!whoami`, and `/scaramouche`) by capturing the original interaction's epoch before the first `await`. In `_duo_autoplay_loop`, the initiator's privacy epoch is captured before fetching channel history and the target's as soon as the target message is known; before `upsert_user`, generation, delivery, `add_message`, `resolve_duo_story`, and `bump_duo_session`, autoplay rechecks both epochs and re-reads the duo session from SQLite via `get_duo_session` so a deleted initiator's session and records are never recreated. A wipe button runs again only its own deletion (`retry(user_id, request_id)`), verified both under the per-user lock and atomically inside `BEGIN IMMEDIATE`, and only while that request is unfinished: pressed after it has finished (also racing the automatic rerun), it does not bump the epoch or create a new job, deletes nothing more, and says so, so what they said after the wipe stays.

Discord keeps what a person wrote after their data is deleted, so the bot does not reuse it: a message written before
its human author's latest deletion finished (so also one written while it ran), or while a deletion of theirs is
running or unfinished, is left out of duo autoplay target selection, the channel context and quoted/replied-to messages.
The time comes from the coordinator (`deletion_cutoff`: in memory for this process, else the latest `completed_at` of a
COMPLETE job in `privacy_deletion_jobs`, kept `retention_days`, so it survives a restart); nothing new about the person
is stored. The channel context also records the deletion epoch of everyone quoted in it (`channel_contributors`, taken
before each person's check): if one of their deletions starts before the reply is made, generation reads the channel
again without them (before each attempt and when a provider retry is withdrawn for it), discards a draft made from
their words, and withdraws the reply if the context cannot be made current. A reread leaves out everything of a stale
contributor (their messages, quotes of them and his replies to them, `channel_excluded`). The contributor set travels with the reply
(`interaction.reply_contributors`): learning, the voice note, the home relay and every save stop if one of them is
deleted meanwhile, and the saves hold a write slot of each contributor and check again right before their transaction
commits (`Memory.add_messages(..., still=)`); plain text already made may still go out, unsaved. A picture or video in
the message being replied to carries its author's epoch the same way (`reference_contributors`): reading it, the vision
call, the reply and its save all stop if that person's deletion starts, and the two records of the exchange are saved in
one transaction or not at all. Commands set up a profile (`_setup`) only inside `PRIVACY_DELETION.writes` under the
epoch the command arrived with, reading it back inside the same write (reading makes the preferences row), so a
deletion that finishes while one waits is not undone; a deletion also removes the person's own cooldowns (`phrase_cooldowns` scoped `user:<id>`). Background features capture
the person's epoch when their data is loaded and recheck it, and that the record still exists, before each provider call,
send and write: reminders (`reminder_pending`; a withdrawn reminder is neither sent nor marked done, the deletion removes
it), proactive weather (their epoch and `weather_opt_in` for the same place, rechecked right before the weather service,
after geocoding, before each of its requests and before the result is cached; no message, no cooldown row), pop quizzes (material only from the current
channel, never a DM line in a server; `active_trivia` written inside `PRIVACY_DELETION.writes`) and fake typing.

`!forget <topic>` runs inside `PRIVACY_DELETION.forgetting(user_id)`. It moves the person's deletion epoch on, so
everything of theirs already under way (a text or voice reply being typed, generated, delivered or learned from, a
quiz or reminder being prepared) saves nothing more, exactly as for a deletion; a text reply already made is still
delivered, unsaved (the owner's decision). It clears their live call lines, then waits, without a time limit, until
every other handling of theirs admitted before it has ended (the handling of this "!forget" message and of any other
"!forget" of theirs waiting its turn aside, `_parked`: two sent close together used to wait for each other for ever;
after ten seconds he says he is still finishing), and only then deletes and confirms. In a DM the scene is cleared
under their user ID, where DM replies keep it, and under the DM channel's ID for older data. For 14 days, in this
process only and storing nothing, a message of theirs from before the forget that mentions the topic is left out
wherever channel history is read again (the channel context, quoted messages, duo autoplay;
`FORGOTTEN_TOPIC_SECONDS`), and so is his own reply to them that repeats it; Discord itself still holds them. Meanwhile their new writes wait for it (at
most `fence_wait_seconds`, 60 s, then they are refused), so nothing they say after the forget is deleted with it, and
nothing from before it can come back. A write made inside the handling of a message belongs to it: with no epoch given,
`writes()` uses the epoch that handling was admitted under. Interaction learning also goes through a guard
(`_GuardedWrites`) that rechecks before every write.


`Memory.reset_user_local` and `Memory.reset_user_shared` are separately checkpointed. The original `reset_user` remains as a compatible wrapper. Shared bot-pair state in `bot_relationships` is global and is deliberately not user deletion data. Duo sessions initiated by the deleted user are removed; unrelated duo sessions remain.

DM scene history deliberately uses the Discord user ID as its stable `scene_state.channel_id` key. Reset therefore removes the row whose channel key equals the user ID. Guild-channel scenes and other users' DM scenes are retained.

Some server recovery records may outlive a user reset only while needed to restore a temporary channel/server mutation safely. They are **minimal transactional recovery**, not character memory. Personal messages, face templates, relationship memory, and social records are **delete now**. The deletion job itself is **bounded audit metadata**.

Face deletion increments the consent generation before removing every profile owned by the user. That invalidates an in-flight enrollment snapshot and prevents it from saving over a deletion. Repeated deletion is safe. Companion deletion is required only for the configured owner; an unavailable authenticated relay leaves the job retryable rather than silently succeeding. Raw screenshot and voice audio remain ephemeral and are not added to the ledger.

## Runtime collection policy

| Collection | Classification | Lifetime / maximum | Restart behavior |
|---|---|---:|---|
| `_background_tasks` | active task registry | explicit startup/shutdown lifecycle | cleared |
| `_transient_tasks` | active task registry | task completion callback | cleared |
| `_tedtalk_active` | ephemeral in-flight set | `finally` cleanup | cleared |
| `_typing_gag_inflight` | ephemeral in-flight set | `finally` cleanup | cleared |
| `_processed_msgs` | dedup structure | 1 hour / 500 | cleared |
| `_tedtalk_cache` | bounded cache | 2 hours / 128 | cleared |
| `_weather_cache` | bounded cache | 1 hour / 256 locations | cleared |
| `_voice_state_cache` | bounded cache | 30 days / 2,048 users | cleared |
| `_presence_activity` | bounded cache | 6 hours / 4,096 member-guild pairs | cleared; member removal also evicts |
| `_hostages` | ephemeral gag session | 24 hours / 512 users | cleared intentionally |
| `_member_announcement_last_sent` | safe small cooldown map | 24-hour lazy pruning / 2,048 guilds | cleared |

`BoundedTTLCache` uses a monotonic clock, lazy stale pruning, and deterministic oldest-entry eviction. No cleanup thread and no external cache service are required. Voice smoothing formulas, Fish Audio behavior, and user-visible character behavior are unchanged.

## Operational rules

- Back up both SQLite files before a manual schema intervention.
- Never delete or edit a `schema_migrations` row to force a production migration. Diagnose and repair the underlying schema instead.
- A `RETRYABLE` deletion is incomplete. Restore the unavailable subsystem and use the user's reset confirmation again. One left at `writes_in_progress` needs no repair: it runs again by itself, or with the reset confirmation after a restart.
- Do not put personal content in migration logs, deletion logs, or audit records.
- The shared schema remains additive and compatible with the current Wanderer generation; changes requiring a coordinated Wanderer release belong in a separate batch.
