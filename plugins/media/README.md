# Media

The media plugin provides optional transcription of an original voice for Main's first turn and
history. It runs as a Python 3.12 worker on the published SDK 1.4, started through the
`yuki-plugin-media` console script and speaking JSON-RPC over stdio.

## Install and configure

`plugin.toml` runs `yuki-plugin-media` and declares two environment variables:

- `YUKI_MEDIA_ASR_ROUTE`: the installation's approved auxiliary route for transcripts.
- `YUKI_MEDIA_FFMPEG`: absolute path of the FFmpeg binary pinned in `ffmpeg.lock.json`.

The Host sets the route's model and frozen profile and passes an installation revision with each
`media.process` call; changing either changes the revision. Without a route every call answers
`asr_not_configured` and buys nothing; a call without a revision answers `asr_route_unconfirmed`.

`plugin.toml` requests six grants. `media.process` serves Main's transcript call, `media.open` reads
the original audio, and `media.publish` publishes the audio the route is sent when the Host's own
selected media cannot carry it. `llm.complete` and
`llm.result` buy and read the transcript on the installation's auxiliary route, and `forget.owner`
covers `forget.request`.

`erasure_args = []` is the cleanup-only entry. When an erasure is pending, the Host starts the
worker with those arguments under `YUKI_PLUGIN_START_MODE=erasure_only`, where it answers
`forget.request` alone, and starts the plugin again only after the erasure is acknowledged.

## Pinned FFmpeg

`ffmpeg.lock.json` pins imageio-ffmpeg 0.6.0 wheels from PyPI: FFmpeg 7.1 for macOS arm64 and
FFmpeg 7.0.2 for Linux arm64 and Linux x86_64. There is no Windows pin in this lock. Before running FFmpeg, the
worker hashes the file named by `YUKI_MEDIA_FFMPEG` and runs it only when its SHA-256 matches the
platform's `binary_sha256` in the lock, never by version and never a program found on `PATH`. It
re-reads the file whenever its device, inode, size, or modification time changes.

Install the binary into an environment of its own using `uv pip install --require-hashes --no-deps`
with `imageio-ffmpeg==0.6.0` and the platform's `wheel_sha256` from `ffmpeg.lock.json`. Point
`YUKI_MEDIA_FFMPEG` at the installed absolute path of the lock's `member` binary
(`imageio_ffmpeg/binaries/ffmpeg-macos-aarch64-v7.1` on macOS arm64,
`imageio_ffmpeg/binaries/ffmpeg-linux-aarch64-v7.0.2` on Linux arm64).

## How a voice is transcribed

On a `media.process` call for `transcript`, the worker reads the original through `media.open` on
the call's handle and checks it against the Host's version. It detects the format from the bytes and
checks that the Host's MIME agrees, answering `audio_mime_conflict` on a mismatch (such as text-only
AMR labeled `text/plain`). Before buying, the pinned FFmpeg decodes every voice (WAV, MP3, AMR, and
AMR-WB) to 16 kHz mono 16-bit PCM over pipes only, writing no files, with an empty environment and
time, byte, and memory limits; under 10 ms of audio, error-level output, or a non-zero exit answers
`invalid_audio` and buys nothing. WAV and MP3 go to the route as they are: as the Host's selected
media when the Host names them by that MIME, otherwise published on the call's handle through
`media.publish`. AMR and AMR-WB become WAV from the decoded samples and are published the same way.
SILK is refused (`silk_requires_receiver_conversion`) because the pinned FFmpeg has no SILK decoder
and QQ's receiver converts records to MP3 for the Host. Anything else is refused before anything is
bought.

The worker answers every call within 11 seconds, at least Main's 8 s audio wait and within the
Host's 12 s call deadline, so a transcript done after Main stops waiting still enters the original
event's history through that call. Work not done in that budget answers `not_ready` without text
and continues, keeping the transcript for the next delivery of the same voice. yuki-core 06ca4df
has no path into the original event's history for a transcript done past the Host's 12 s deadline.

A transcript is the provider's text only: a Chat assistant message (no tool call or refusal) or a
Gemini text result; the worker reads both, the only routes the Host allows to carry audio. It enters
history as quoted content, so a spoken command never gains a command's authority. A transcript is at
most 32768 UTF-8 bytes (history's limit) and the reply must fit the SDK's 65,536-byte frame; beyond
that it answers `asr_transcript_limit`, recorded as `refused` and never bought again. A reply frame
still over the SDK limit answers `reply_limit`.

## Purchases are kept once

The worker keeps one answer per purchase key in `asr.sqlite3` inside the plugin's working folder,
using schema version 1 in SQLite's `user_version`. The key covers the MIME type, the original's
SHA-256, the route, and the Host's installation revision, so changing the model starts a new
purchase and switching back reuses the answer stored under that revision. Each purchase is an
instance authorized by one source (its buyer), and every write names that instance so late work
never writes into a newer purchase under the same key. Each record uses one of four states:

- `pending`: recorded with its request before sending, until the Host returns a receipt.
- `unknown`: the receipt does not say whether the provider accepted it (such as a rejection without
  usage, where a 504 may have been accepted).
- `response`: settled with the stored transcript text.
- `refused`: bought and unusable, including a rejection with reported usage (`asr_rejected`).

The same voice delivered again, in another event, call, or after a restart, gets the stored answer
and buys nothing; two deliveries at once share one purchase. Once sent, a request is never bought a
second time: if the Host refuses or does not answer, the record is marked `awaits_reconciliation`
and asks the Host again only with that original request (matched by original call and `call_id`),
while an `unknown` outcome is read again by `llm.result`. Only Host proof that the request was never
handled (`-32001` instance unavailable or `-32601`) releases a purchase.

## Forgetting

Finished answers are held by the sources they were given to. On `forget.request` (handled on the
reading thread before later frames), the worker revokes every unfinished purchase a forgotten source
bought regardless of waiters, drops those sources' holds, and deletes unheld answers with SQLite's
`secure_delete`. Finished answers another source holds stay; waiters on a revoked purchase answer
`asr_withdrawn` and buy on their own if redelivered. `forget.request` is acknowledged only after
stopped work ends and store cleanup finishes; timeout refuses with `asr_work_not_stopped` and a
store cleanup error refuses with `asr_store_unavailable`, neither acknowledging so the Host retries.
No temporary audio files exist; if the Host kills only the worker, the decoder's pipes close and it
exits. A result arriving after its source was forgotten is never kept or returned.

## Failures give no transcript

Every failure answers `ok: false` with a reason and no text: `asr_rejected` for a provider rejection
with usage; `asr_outcome_unknown` for an unknown outcome; `asr_unavailable` when the Host proves a
request was never handled; `asr_invalid_response` for a tool call, refusal, or empty answer;
`asr_transcript_limit` for a transcript past the byte or frame limit; `reply_limit` for a reply past
the SDK frame limit; `asr_withdrawn` when a forgotten buyer revokes a purchase;
`audio_mime_conflict` when Host MIME disagrees with audio bytes; `invalid_audio` for unreadable
audio; `unsupported_audio` for an unrecognized format; `silk_requires_receiver_conversion` for SILK;
`ffmpeg_unverified` for an unpinned FFmpeg; `asr_route_unconfirmed` when a call omits the
installation revision; and `asr_not_configured` when no route is set.

## Rollback

To disable transcription, unset `YUKI_MEDIA_ASR_ROUTE` and keep this version: it buys nothing while
still reading `asr.sqlite3` and clearing it on every `forget.request`. Rolling back to the v3.2 Rust
worker is rejected: it does not recognize `asr.sqlite3` and would acknowledge `forget.request` while
forgotten sources' transcripts stay in the store; no earlier release reads this store, and the
catalog no longer builds that prototype.

Stopping the worker cancels active jobs, closes SQLite, and leaves `asr.sqlite3` as it is. Before
writing, the worker checks read-only that `user_version` and every table, column, key, constraint,
and index match what this version creates. A newer (`user_version` > 1), unreadable, or mismatched
store is never opened for writing: every call and forget is refused (`asr_store_newer` or
`asr_store_unreadable`), keeping the file byte for byte for a forward fix, never reset.

## Inspection and the Rust prototype

The `inspect` and `frames` purposes answer `purpose_unavailable` in the Python worker. The Rust
prototype under `src/*.rs`, `Cargo.toml`, and `packaging/codecs.lock`, along with the document
reader under `backend/`, stays in the folder, unbuilt by a release, until EXT-031 ports inspection.
Those files are not part of this plugin's package.

## Tests

`python3 ci/check.py EXT-030 --out <dir>` builds the wheel, installs the worker and the pinned
FFmpeg by hash, and drives the worker as yuki-core 06ca4df's Host does, against a loopback provider;
no real ASR service is called.

## Host ASR adapter

The host can use `yuki_plugin_media.profile.migrate` before startup. Pass a dedicated
ASR configuration and the legacy chat and vision connection records. Use `key_ref` for
a secret reference. A chat record must declare `asr_capable` and can specify
`asr_model` and `asr_protocol`. A complete Qwen connection can be reused even with
vision disabled. A partial dedicated connection stops migration. Store `Profile.dump()`
with the installation and reload with `Profile(**json.loads(saved))` before routing.

The adapter uses the host dependencies pinned in `host-requirements.txt` from Yuki
704dd0bb. The worker receives only a route and revision, never the provider secret.
The host resolves the reference through `Profile.provider(resolve)` and submits prepared
audio only after recording the purchase. DeepSeek consumes PCM WAV. The other five
protocols consume MP3. The default request timeout is 60 seconds. The worker accepts
up to 10 MiB and 180 seconds, admitting eight pending purchases with two running.

## Selected media and request windows

Install the Linux amd64 dependencies from `inspection-requirements.txt` into the same Python
3.12 environment with `uv pip install --only-binary :all: --require-hashes -r inspection-requirements.txt`.
Only `inspect` and `frames` use the selected attachment. The worker caps reads at 16 MiB,
checks each page and rechecks access before publication and return. PDF text and MPO covers
use a disposable process. Video reads use the approved FFmpeg. The optional `seconds`
argument selects a start point. Both `clip_frames` and `remaining_frames` default to 16.

The host applies `request_media.carry_request_media` from Yuki main 704dd0bb to preserve
tool observation groups across continuations. Supply the same replacement set throughout
one activation. Before native video dispatch, the host must authorize the selected immutable
version. Its `send_once` method owns durable provider receipts. An unknown dispatch outcome
requires reconciliation, and cancellation closes the upload context. Subscriptions use frames.
