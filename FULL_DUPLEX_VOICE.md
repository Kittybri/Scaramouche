# Full-duplex voice foundation

Optional character/party features layered on this controller are documented in
[ADVANCED_VC_FEATURES.md](ADVANCED_VC_FEATURES.md). They do not waive the live
receive smoke-test release gate below or introduce another audio pipeline.

This is an **experimental receive path** entered on an explicit join request.
Once joined, it automatically processes human speech in that VC. Speech is sent
to Groq for transcription; relevant conversation can enter ordinary bot memory.
Raw audio is not stored by this bot. There is no Discord transcription notice or
live-VC preference gate. Share this GitHub disclosure with server participants.
Existing text, voice-note commands, Fish voice IDs, emotion/VoiceState, home audio,
lullaby and deliberate duo orchestration remain in place. Nothing autojoins a VC.

## Stack and compatibility decision

Discord's [voice documentation](https://docs.discord.com/developers/topics/voice-connections)
requires DAVE for ordinary calls from March 1, 2026. Connecting successfully does
not prove incoming audio can be decoded. The upstream receive extension does not
provide a stable merged DAVE path at the time of this implementation.

`requirements-voice-receive.txt` pins:

- discord.py **2.7.1** (the framework is unchanged)
- PyNaCl **1.5.0**
- davey **0.1.6**
- webrtcvad-wheels **2.0.14**
- discord-ext-voice-recv from **LeadFreeCandy/discord-ext-voice-recv**, commit
  **bec048127f4148fd147afa3182c3771b6955dc08** (installed version 0.5.3a181)

The isolated fork supplies the narrow transport→DAVE→Opus path from
[upstream PR 62](https://github.com/imayhaveborkedit/discord-ext-voice-recv/pull/62).
See also [corrupted receive issue 53](https://github.com/imayhaveborkedit/discord-ext-voice-recv/issues/53)
and [transport key rotation issue 59](https://github.com/imayhaveborkedit/discord-ext-voice-recv/issues/59).
It is **unmerged experimental code**, not a maintained/stable compatibility guarantee.

`receive.py` is the only extension-dependent module. Its adapter rejects unknown,
self, bot and unenrolled speakers before decryption; requires a ready DAVE
session and an incremented authenticated-decryption success counter (not merely
plaintext passthrough); refreshes the transport key; suppresses upstream packet/key
debug logging; fixes stop-aware keepalive and SSRC cleanup. discord.py still owns
MLS negotiation. Unsupported transport modes fail closed. Replacing the adapter
does not require replacing the session, STT, character engine or Fish backend.

## Setup (not performed on the production host by this change)

Use a dedicated Python **3.11 or 3.12** virtual environment. Base controller tests
also run on the existing Python 3.9 environment, without optional receive packages.
Python 3.13+ is not supported here because `audioop` was removed.

```sh
python -m pip install -r requirements.txt
python -m pip install -r requirements-voice-receive.txt
python -c "from voice_conversation.receive import check_dependencies; check_dependencies()"
ffmpeg -version
```

Install system FFmpeg and libopus (for example the distribution's `ffmpeg` and
`libopus0` packages). If Opus is not automatically found, set `VOICE_OPUS_LIBRARY`
to the absolute path of its trusted shared library. Do not install py-cord alongside
discord.py: the adapter detects and rejects that conflicting installation.

No channel-ID allowlist or per-session enrollment setting is required. A bot joins
the requester's current server VC after an explicit join request, if Discord grants
View Channel, Connect and Speak. Configure the existing `GROQ_API_KEY`, Discord token and Fish
credentials normally; never paste credentials into chat. Grant View Channel,
Connect and Speak. Send Messages in the VC's text chat is recommended for status
and failure messages, but is not a prerequisite to connect.

## Controls and automatic listening

Starting a session automatically includes eligible humans who are already in the
channel. Eligible humans who arrive later are included automatically and receive
a bounded in-character greeting when the
bot is free (skipped while a privacy deletion for that person is running or unfinished, or if their deletion completed after the greeting was queued; `forget_call_lines` also cancels queued greetings for that person, and partner-arrival greetings apply the same epoch and pending checks for the participant they submit under). A greeting waits up to 20 seconds for a free playback slot. Every
greeting says the human's display name; a return during the
same bot session uses a distinct rejoin line (about half of arrivals get no greeting). A newcomer he greeted may
answer for 30 seconds from when his greeting finished playing (a greeting that never played opens no such window,
and the greeting itself does not lengthen it) without saying his name, while the person he was already talking
with keeps the conversation; if he answers the newcomer, both stay in it. With nobody else talking to him, the
newcomer gets his attention on arrival, as before. Bots are never included.
When a full call loses someone, a person already waiting in the channel is heard from then on. Leaving the
channel immediately removes the human from the live routing set and drops only their own queued audio (a mute or
a move in another room changes nothing here); rejoining includes them again automatically. A join request from
text must be put to him and ask him to come in, as the whole message ("Scara, join voice chat", "Scara, can you join
voice chat?", "Scara, join us in vc please", or the bare "Scara, voice chat?"); someone else joining ("Scara, can
Pearl join voice chat?", "Scara, I asked Pearl to join the call"), a remark ("Scara, voice chat ended", "Scara,
your voice chat was fun yesterday"), a refusal ("Scara, no voice chat please", "Scara, nobody wants you to join
voice chat") or a statement about themselves ("I can't join voice chat") is not one. His name has to say who is
asked, opening the invitation or closing it ("Join voice chat, Scara"): a name only in what they go on to say is
someone they talk about ("Join VC and tell Scara to come too", "Join VC so we can talk about Scaramouche"). What
follows the invitation may say why or what for, also with a "no" or "don't" in it ("Scara, join the voice channel
and tell me what happened", "Scara, join VC because I have no one to talk to", "Scara, join VC and don't forget to
say hello"), but not take it back ("Scara, join vc and no, I changed my mind", "... and never mind", "... and actually
don't join", "... and keep me company. Wait... no.", "... and keep me company. Actually, please don't.", "... and
wait—no!", "... and actually do not."). Asked from outside voice, he picks only a room the person asking could join themselves.
The bounded participant limit remains enforced. `!voice on/off` controls voice-note
output when there is no live session; during a live session, `!voice off` is a
legacy alias that ends the whole session, not a per-person setting.

| Command | Behavior |
| --- | --- |
| `!voice start scaramouche` / `start wanderer` | Join only the named bot to your current server VC; eligible humans are included automatically |
| `!voice start` / `join` | Existing shared command; both online bots may join |
| `!voice stop` / `leave` | Anyone in that VC, the initiator, or a server manager ends the whole session |
| `Scara, leave voice channel` / `Wanderer, leave voice channel` | Plain text gets a brief in-character farewell before the named bot leaves; `leave voice channel` asks both bots to leave |
| Say `Scaramouche leave voice channel` / `Wanderer leave voice channel` in the VC | The addressed bot speaks one in-character farewell, finishes playback, then disconnects. The spoken word sequence must be exact; STT punctuation/case does not matter. |
| `!voice mode direct_only` | Optional strict mode requiring the bot's spoken name |
| `!voice mode conversation` | Default: answer the focused participant for 90 seconds after playback; explicit partner addressing clears focus |
| `!voice mode active_room` | Answer any eligible human in the active room; never bots or people outside it |
| `!voice interrupt keyword` | Default: a clear interruption phrase from the focused speaker or the person he is answering, or real words said over a reply being voiced by the person it is for (while he answers a newcomer, the newcomer; not noise, echo, "okay"/"yeah", or a request to go on such as "please don't stop", "keep going", "no hurry" or "sorry, go ahead", which is not a new question to answer afterwards either; it counts only as the whole line, so "Scara, I can't go on like this", "Go ahead, what's your favorite game?", "stop, don't keep going" and "go on. Actually, stop" are real words; "no" is a stop word only when it opens the line) |
| `!voice interrupt natural` | Sustained speech from the person he is answering (else the focused participant) can stop output |
| `!voice interrupt off` | Finish current output before handling another turn |
| `!voice interrupt me natural` | Override your own session interruption preference |
| `!voice status` / `session status` | State, targeting, active-human count and receive evidence |
| `!voice diagnostics` | Owner-only DM attachment with sanitized metrics/events |

Session-wide mode changes require initiator/server-manager authority. Owner status
does not bypass Discord permissions. The voice-note preference no longer gates
live-VC listening. A participant can leave or mute the VC
to stop sending their own audio, or ask the bot to leave in text to end the whole session.
Ordinary `!voice some text`, `!speak` and `!say` still use existing voice-note behavior.
Session participation resets on stop, channel move/deletion, or disconnect.
Starting a new session includes humans currently in the VC automatically. No background process
automatically joins a voice channel after a disconnected session. A start that is cancelled after connecting but
before its session exists (the command, or the bot shutting down) disconnects again, and leave/shutdown also
disconnect any connection that never got a session.
An MLS epoch/transport-key update on an otherwise intact connection is handled by
the receive adapter. A broken receiver is stopped, not silently restarted.

## Processing and bounds

`Discord RTP → transport + DAVE → Opus PCM → per-user VAD → bounded STT → existing
character response → existing VoiceState/Fish → cancelable sentence-chunk playback`.

WebRTC VAD operates on 20ms frames downmixed/resampled from 48k stereo to 16k mono.
Defaults: 120ms speech onset, 240ms minimum utterance, 900ms trailing silence,
320ms sustained natural barge-in, 12-second maximum utterance. Configure with
`VOICE_SPEECH_START_MS`, `VOICE_SPEECH_MIN_MS`, `VOICE_SPEECH_END_MS`,
`VOICE_BARGE_MS`, `VOICE_MAX_UTTERANCE_SECONDS`; invalid/unbounded values reject startup.
A sentence also ends once the last 900ms are mostly quiet (`VOICE_ENDPOINT_SPEECH_RATIO`, default 0.35, the
largest share of speech frames still counted as quiet), and audio counts as speech only with a dense 400ms
stretch (`VOICE_MIN_SPEECH_DENSITY`, default 0.4). Replies are voiced piece by piece: the opening sentence on its
own, each following piece synthesized while the previous one plays. Playback levels every clip to
`VOICE_LOUDNESS_LUFS` (default -18; `off` disables it; FFmpeg's filters are checked once, off the event loop, when
the first session starts), and `VOICE_EMOTION_TAGS=off` turns off the Fish S2
delivery cues and speed changes chosen from the voice state. When Fish is not configured or returns no audio,
the reply text goes to Google text-to-speech (gTTS) instead, so Google also receives what he says, which can
include words a caller said; there is no setting to turn this fallback off.
Whisper is given the spoken language (`VOICE_STT_LANGUAGE`, default `en`; `auto` lets it detect the language).
When Discord stops sending someone's audio altogether (its own voice detection has already waited), their sentence
closes after 600ms instead of the full trailing wait (`VOICE_PACKET_GAP_MS`, 200 up to the trailing-silence value;
unset, it is 600ms or the trailing-silence value if that is shorter).
Silence/noise does not create an STT job. A wall-clock flush handles Discord ceasing
to send silence packets. Different speakers have separate audio buffers. Overlap
delays replies; a bounded same-user continuation can be joined. A line that stops where a sentence cannot end
("I thought the answer was", "I was going to say", "and then the", "um") or trails off waits up to 2 seconds
from when they stopped for the same speaker to go on, and their next words are joined to it; someone else talking
in the pause does not end the wait (their turn stays queued). Finished answers ("I think so", "Yes, I am", "I
already told her.") do not wait. This is a heuristic, not perfect conversational endpointing.

Hard bounds: 2 sessions/bot, 1 per guild, 4 participants/session, 128 queued PCM
frames, 2 pending STT jobs, 1 active STT request/session, 1 active LLM and 1 active
TTS request/session, sequential playback/no audio chunk backlog. Stale utterances
expire after 15 seconds. New pending utterances displace oldest pending ones.
Provider slots remain occupied while uncancelable SDK work finishes, preventing
interruption storms from launching unlimited requests. Waiting for a busy slot is
bounded to 15 seconds; awaiting its result is bounded to 90 seconds. Shutdown
cancels async wrappers; an already-running SDK thread may finish its own timeout.

[Groq speech-to-text](https://console.groq.com/docs/speech-to-text) uses
`whisper-large-v3-turbo`, WAV in memory, a 10-second HTTP deadline and no retry loop, except that a rate-limited
key (HTTP 429) hands the same request to the next configured Groq key (`GROQ_API_KEY_2`, `GROQ_API_KEY_3`), once each,
rechecking the utterance's `still` callback before every attempt (including backup-key rotation and continuation audio)
so deleted audio is never resent.
This endpoint provides **final utterances, not streaming partials**. KEYWORD mode
therefore waits for final STT and is slower than NATURAL mode. NATURAL does not
wait for STT to stop output. Its configured 320ms threshold is a tuning value,
**not a measured end-to-end latency guarantee**. Other STT providers can implement
the `STTProvider` interface; current `supports_partials=False` is explicit.

Each reply is generated as speech, not as a text message. The reply pipeline gets the length chosen for it (short or
a few sentences, weighted by his mood, or up to about ten sentences when someone asks him for a story or an
explanation; a topic word, a report, an offer or a refusal does not count), the last three minutes of the call
labelled by speaker (at most 14 lines, his own included; the line he answers follows as the message instead of
appearing twice) in place of the text channel's history, and the voice rules last, right before the line he
answers. It searches the web only when someone asks him to look something up ("search the weather", "can you
google Kyoto", "What's the population of Japan? Look it up."; not "don't search", "I'll look it up myself" or "I
look up to you"), and only what they asked him to look up goes to the search provider, never a part they ruled out;
for "look it up", only the subject said right before it: the earlier part of the same sentence ("What's the score,
look it up"), else the sentence just before it, and of either a question asked outright, else the clause nearest
the request; never a remark about themselves or anyone else, or an aside ("My appointment is at noon, what's the
weather in Kyoto? Look it up.", "What's the weather in Kyoto, she's at the hospital. Look it up." and "Kyoto weather,
btw Pearl lives there. Look it up." look up only the weather). When that is not clear ("Look it up." on its own,
only a remark just before it, or something they ruled out), nothing is searched and he asks what they want looked up
instead of guessing. A query stops at a remark of their own or about someone else, an aside or a reason, also one
joined on with "and" or "so" with or without a comma ("tomorrow's weather, my appointment is at noon", "the weather, and my appointment is at
noon", "the weather, Pearl lives in Kyoto", "the weather in Kyoto, and Pearl's sick", "the weather in Kyoto, and Pearl's
mom is at the hospital", "pharmacies in Kyoto and Pearl is at the hospital", "pharmacies in Kyoto and Pearl's mom is at the hospital", "when the pharmacy opens and Pearl is at the hospital", "the weather, by the way she's at the hospital", "tomorrow's weather
because I'm going out", "the weather so I know what to wear"), and at a refusal, also a polite one ("the weather,
please don't include my address"), but not inside a number or a name ("3.5 miles", "Seattle, Washington"), at an
unpunctuated "and" joining two capitalized subject names of one question before its verb (after an optional
`many`/`much <noun>` for "how many"/"how much", the text between the question opener and "and" consists only of
determiners and capitalized words with no `to <word>`, judging verbs only in lowercase so capitalized "Will", "May",
or "Mark" stay names: "when Will and Jada met", "when Bonnie and Clyde met", "when Pride and Prejudice was published",
"how many games the Bulls and Lakers won", "when Romeo and Juliet was published",
"when Tom and Jerry was created", "when Taylor Swift and Travis Kelce met", "how many games the Lakers and Celtics
won last year", "who Simon and Garfunkel was", "where Lewis and Clark went", "whether Ben and Jerry's is open",
"when the Beatles and the Stones toured"; a complete clause before "and" containing a lowercase auxiliary/list verb,
a `to <word>` infinitive such as "where to eat in Kyoto" / "where to buy medicine in Kyoto" / "where to find a pharmacy
in Kyoto" / "how to reach Kyoto", or a lowercase 4+-letter `-s`/`-es`/`-ed` word outside a determiner/quantifier
phrase cuts as before; anything else is ambiguous—such as "when the warriors and lakers met", "when romeo and juliet
was published", "when the kids and Pearl was at the park", or "when the tulips bloom and Pearl is at the hospital"—and
searches nothing while asking what to look up instead of guessing or truncating), or at a
compound query or question ("flights to Kyoto and Osaka", "how big Tokyo and Osaka are", "the weather in Kyoto and what's on in Osaka", "the movie and what's in it"); his name is not part of it ("Look up the weather, Scara"). The
subject of "look it up" is cut the same way, and his name alone is no subject ("Scara, my appointment is at noon. Look
it up." asks what to look up). A search they call off is not made ("Look up the weather in Kyoto. Actually, don't
search.", "Look up the weather in Kyoto. Please don't search.", "Look up the weather in Kyoto. Actually, please don't.",
"..., never mind", also said without a pause: "... in Kyoto Never mind", "... in Kyoto please don't search"), and they are not asked what to
look up either; what they ask for after calling one off stands ("Never mind, look up flights to Osaka."), and ruling
something out or asking about it is not calling it off ("Don't search my address.", "Look up the weather in Kyoto,
please don't include my address", "never mind the rain", "How do I
cancel it? Look it up.").
Before text-to-speech, links (a Markdown link keeps its text), mentions, markdown, numbered-list markers and
bullets and emoji are removed, "2 * 3" is read as "2 times 3", and the reply is cut within 300 characters (short),
600 (a few sentences) or 1400 (a story): at the last whole sentence that fits, else the last clause break, else a
short whole sentence, else a word, never after a title like "Mr.". The cut also applies when a reply carries
incidental context (an interruption, a reminder that someone once left mid-speech, the features' check that stops
banter on "Are you serious?"). Scripted lines, features with their own turn (duo handoffs, games), distress and a
plain request for urgent help are not cut.

## Cancellation, memory and safety

Generation IDs invalidate old LLM/TTS results. Playback stops the sending side
only, leaving receive active. Sentence-first chunks reuse existing Fish synthesis;
there is no TTS model change or speculative streaming rewrite. Completed chunks
enter assistant history and delivery callbacks. The unfinished chunk is treated
conservatively as unconfirmed; its full text is never saved as delivered. Drafts
do not enter the normal delivered-reply/self-behavior callback. The next relevant
turn receives compact interruption/progress context, not a canned jealous reply.
The existing protective/distress prompt is applied to voice transcripts too.
VAD events do not create grudges.

Raw PCM/WAV/MP3 stays in bounded RAM buffers and is discarded after processing;
there is no recording/debug archive. Only relevant handled transcripts enter the
existing conversation/memory system. Lines said aloud in the call by enrolled participants are also kept in RAM for
three minutes (at most 14 lines) as the call transcript, which goes with his next reply prompt in that call to the
reply model, as a text channel's recent messages do. Older lines are deleted during the call, the whole transcript
when the session stops, and a person's lines when they leave the call. A reply that was already being written
when they left may still mention what they said aloud moments before, also to someone who joins before it is
spoken; what he says then is part of the call and of his history with the person he answered, like anything else
he says, so later replies can see it in his own words. STT receives speech from humans in the active
VC to decide whether it addresses the bot; this is not on-device transcription.
Already-transmitted provider requests cannot be recalled after a session ends. User input
already accepted for generation may finish existing memory updates (unless that person's data is deleted
meanwhile, below), but unsaid assistant drafts are not recorded as delivered. Provider retention policies remain
separate from local deletion. Do not speak credentials to the bot: as in text chat, a line that discloses one
("my password is ...", an API key) is never sent to the reply model, kept in the call transcript or given to a
feature; if it was said to him, he says so instead of answering (after his current reply, if he is busy, however
long that reply runs and even when someone else asks him something meanwhile; that question is answered after the
warning).
Privacy deletion and `!forget` also remove that person's lines from any live call transcript, cancel their queued
arrival greetings, and drop speech of
theirs still queued or being transcribed, and a warning he still owed them, so it cannot come back after the
deletion. From the very first captured audio frame of a segment, the segmenter/session records the speaker's privacy
write epoch and marks the segment if a deletion of that speaker is running on any frame fed into it, carrying both onto
the `Utterance` and into `enqueue` (without overwriting them on queue) alongside the session speaker epoch, and carries
one shared `still` callback through transcription (including backup-key rotation and continuation audio), feature
handling, and reply generation/synthesis/playback/memory saves (`remember`). Speech captured during a running deletion
or whose privacy write epoch changed since its first frame is discarded before entering the call transcript or features
even if the deletion completes during the 600 ms silence gap before `enqueue` or during transcription (spoken stop and
leave controls still work). A reply's call transcript metadata in `_transcript_snapshots` keeps no spoken text at all
(it stores only contributor epochs, the answering uid, and the oldest line timestamp, keyed by the SHA-256 digest of the
transcript, purged on `forget_lines`/`forget_speaker`, dropped when lines expire on `prune_call_log`, and dropped when
the reply finishes). Right before calling the reply generator (and on every provider retry or key rotation, or if a
transcript block's snapshot lookup misses in `make_reply`), if any contributor's epochs changed or the snapshot is
missing, the transcript is rebuilt from the current call log without their lines (or the reply is withdrawn fail-closed
if the session stopped, the speaker left, or rebuilding is no longer possible). The reply pipeline also carries the
requester's session speaker-epoch validity callback from `Session.answer` through `make_reply` into `get_response`, so
`!forget <topic>` (`forget_call_lines`) during a live voice reply blocks provider calls and SQLite writes too. After
generation completes, and again before speech synthesis (and inside the TTS worker), before each piece is played, and
before `note_line`, `remember`, and the `bot_spoken` feature event, the session checks that every contributor of the
**final** transcript the generator actually used is still current (unchanged session speaker epoch and privacy write
epoch, no deletion running) and discards the answer fail-closed if not (a contributor removed by an in-generator rebuild
does not discard a clean answer, while any contributor remaining in the rebuilt transcript is still checked). After the
pending-deletion check (and after feature routing or `feature_router.permit`), the session
rechecks that it is still active, the speaker is still enrolled, and neither their speaker epoch nor privacy write
epoch changed before adding lines to the call transcript, invoking features, or playing audio. If the pending-deletion
lookup hits a database error, the transcription worker fails closed (drops that utterance, records a bounded
`privacy_check_failed` decision without speech content, and keeps listening); `asyncio.CancelledError` propagates, and
three consecutive lookup failures hand over to `leave_after_failure("privacy_check_unavailable")` (resetting on
success). Voice feature processing for an utterance runs inside `privacy.writes(uid, epoch)` with the utterance's
privacy epoch (never held across speech synthesis or playback), and social-memory writes (`SocialStore.remember`,
`duo_output`) and the Mockingbird `last` cache recheck the shared `still` callback (including session speaker epoch
and revocations, covering `!forget <topic>` and consent revocation) right before writing. A reply that was already being
made for them when their deletion started (a voice reply keeps being
generated after the call cancels it) saves nothing of theirs afterwards: not their message, mood or milestones,
and not what he says to them; this holds for text replies too (including phrase-cooldown records). Once their deletion
has started, nothing more of what they said goes to any search provider (checked again before each provider fallback,
before each provider endpoint retry, after URL/DNS resolution, and before every page request and redirect hop), the reply generator (checked again after
context loading, before every retry draft, and before every API-key rotation), pre-response/media/special-trigger/post-response AI checks (relationship summaries, milestones, greetings, image/video vision, special triggers, `qai`,
`maybe_react`, and `_maybe_food_comment`, checked after awaits and inside blocking workers), or any voice
provider (Fish or its Google text-to-speech fallback, checked inside each blocking worker thread right before the
external request, including after a Fish failure or empty audio), also for an answer
begun before it or one waiting for a provider or worker thread still busy with an earlier job, and voicing a line (or reading their mood
for it) only reads their profile, never makes it again. Voice-note delivery (`send_voice`) rechecks the privacy epoch
immediately before uploading to Discord, distinguishes a withdrawn reply from an ordinary speech failure so it never
falls back to text, and commands calling `get_response` (`!voice`, `!search`, `!solve`, `!lore`, `!translate`,
`!spar`, `!confess`, `!therapy`, `!dm`, duo commands, `!whoami`, and `/scaramouche`) capture the interaction's privacy
epoch before their first `await` and carry it through generation, delivery, and memory saves. Deletions for one person run one at a time; a retry button
reruns only its own unfinished request (never creating a new job after the automatic rerun finished) and the automatic
rerun never creates a new job either. The deletion waits up to 5 seconds for a save already under way, so that it is
deleted with the rest. A save still under way after that: the deletion deletes everything there is, stays queued, and
runs again by itself once that save is done (the wipe button says so). Such a save is the handling of a text message,
from when it arrives until its reply and effects (inside jokes, nicknames, a callback memory) are done, and a voice
reply, from when he starts making it. While a deletion runs or is left unfinished, nothing new is made, greeted, added to
the call transcript, passed to VC features, or saved for them, in the call or in text (spoken stop/leave controls still
work). If the bot restarts before the deletion has run again, it stays queued until they confirm the wipe again
(`!forget all`).

Privacy state is taken where the audio enters. The reader's packet callback asks the deletion coordinator about each
packet as it arrives from Discord (plain counters, no await, no lock), before the receiver's jitter buffer (up to 10
packets) and Opus decoder hold it, and keeps the answer by (ssrc, sequence, timestamp) (the receiver's packets have
`__slots__`); when the decoded audio is written, on the router thread, it is queued with that state (`deliver`), so a
deletion that starts and finishes while audio sits in those buffers still marks it. A packet whose state cannot be read
is dropped, and so is audio with no trustworthy state: from a packet the callback never saw (or whose entry was
evicted), or from one that arrived twice in different states (a duplicate after a deletion started keeps neither; the
first stamp is never overwritten). The queued frame carries the
speaker's deletion epoch and whether their deletion is running. The segmenter keeps the epoch of a segment's first frame and marks
the segment when any frame was received during a deletion or under a later epoch, so audio that waited in the receive
queue while a deletion started and finished is still dropped after transcription. Speech affected by a deletion is
dropped before the credential check, and so is speech from someone whose deletion is unfinished (failed and queued, not
only running), so neither can prompt a spoken warning, a transcript line or a feature callback; a credential warning
said for unaffected speech is saved under the utterance's own deletion epoch. Only a spoken leave is still obeyed, also
when the pending-deletion lookup fails.

The reply length and the call transcript go from the session to the reply pipeline as arguments of their own
(`transcript=`, `voice_length=`), never written into the context text and searched for again by marker: a display name
equal to `CALL_TRANSCRIPT_END` used to cut the transcript short and leave the rest of it, a deleted speaker's line
included, in the extra context. Names and spoken lines written into the transcript cannot imitate its markers either
(`CALL_TRANSCRIPT_BEGIN`/`END` and `VOICE_LENGTH:` in them are written with spaces).


Self/other-bot identity filtering prevents bot-to-bot STT loops. A small exact-text
echo guard also rejects repeated output while that line plays or within 3 seconds after it ended (someone saying
his words later is talking, not echo, also once he has said something else since; repeating an identical line keeps a
bounded record of each occurrence's playing interval so audio overlapping an earlier playback still counts as echo),
never a line whose playback did not start (including one Discord refused to play, restoring the earlier interval), and a
line cut short for 3 seconds from when it stopped. A near
match (misheard, or across two of his lines) counts only for speech heard while he spoke, compared only with the
lines playing then. Both compare when that speech began and ended (its last voiced moment, not the 600 ms of silence
that closed it) with when each line played: a transcript that comes in after he has begun a line is not that
line's echo when they said it before the line began. It is not full acoustic echo cancellation;
use headphones, particularly when both bots are present. Deliberate duo sessions
remain under their existing orchestration. Lullaby will not autojoin an occupied
bot connection. Soundboard playback does not terminate receive.

## Health, metrics and controlled live smoke test

Diagnostics include packet/DAVE/PCM counts, peak RMS, VAD segments, STT success,
queue drops, STT/LLM/TTS durations, time to first playback, spoken chunks and
interruption timing. No transcript, PCM or credentials are included. Speaker IDs
appear only in the owner diagnostic event ring. Times are monotonic process time;
barge-in onset is estimated from received PCM frames, not the speaker's microphone
clock. Stop latency includes the local send thread exiting, not remote audio-device
buffer latency. Unhealthy decryption/Opus, sink failure or prolonged packet-without-
PCM conditions suspend listening and notify once per failure category/session.
Empty quiet channels are not falsely classified as corrupt audio.

Before production use, run in a private test VC with participants who know the GitHub disclosure:

1. Start one bot with `!voice start scaramouche`; confirm no Discord transcription notice appears.
2. A second human joins, receives a greeting, and is included without
   an opt-in command. Speak as two users and check attribution in owner diagnostics.
   The old voice-note preference does not change live-VC enrollment.
3. Say a known harmless phrase addressed by name, e.g. "Scaramouche, what is two plus
   three?" Confirm the spoken answer demonstrates correct transcription.
4. Download `!voice diagnostics`. Require nonzero packets, authenticated DAVE frames,
   valid decoded PCM/RMS, VAD segments and STT success. Joining alone fails this test.
5. Set `!voice interrupt natural`; request a longer answer. Speak a sustained
   interruption; verify audio stops and no old chunk resumes. Ask a follow-up and
   verify coherence. Compare KEYWORD and OFF behavior separately.
6. Test both bots in one VC: their audio must not create human STT turns. Test a
   tiny noise burst, two overlapping humans, headphones vs loudspeaker echo.
7. Ask the bot to leave mid-utterance, leave/rejoin, disconnect/restart, and temporarily
   deny STT/TTS network access. Check bounded queues, recovery notices, no stale
   playback and no stale session state on the next session. Text/ordinary voice notes must work.
8. Download a fresh snapshot; after personally observing speech and cancellation:

```sh
python -m voice_conversation.smoke voice-health.json --speech-confirmed --stop-confirmed
```

The smoke tool checks evidence plus operator attestations; it cannot independently
hear Discord or establish that transcription was correct. A synthetic fixture is
not a live DAVE/MLS call. Do not label receive production-ready until this procedure
has actually passed. See `FULL_DUPLEX_VALIDATION.md` for exact automated results.

Troubleshooting: no packets → permissions/network; packets without DAVE
success → MLS/fork/version; DAVE success without PCM → libopus/decoder; PCM without
VAD → levels/microphone; VAD without STT → Groq quota/network/key; STT but no response
→ direct-only targeting/focus; generation but no audio → Fish/FFmpeg/Speak permission.
An audio reader that stops while the session still wants audio counts as an unhealthy receiver, error or not, also
when it stops without reporting it.
Stop and start explicitly after repairing an unhealthy receiver. This change is a
foundation with known experimental receive risk, not an alternate Discord framework.
