# Memory maintenance candidate

This Rust plugin uses SDK alpha.8. Integrity reports require the CORE-035 Host
pinned in `compat/core-035-integrity/source.lock.json`. Install an explicit
maintenance policy in the Host and point
`YUKI_MEMORY_MAINTENANCE_JOBS` at an existing private operator-owned directory.
Do not expose that directory to models, chat users or unrelated processes.

To scan one authorized page, atomically rename a UTF-8 JSON file to `scan-1.job`:

```json
{"action":"scan","scope":"own","purpose":"quality","integrity":true}
```

The plugin writes `scan-1.result`. Each report retains the original audit
fingerprint and fact revisions. `fact` and `after` select a fact or page. Each
integrity result includes FTS status, missing evidence, checked and invalid event
evidence counts, and the coverage and last attempt for each authorized vector
profile. `action=audit` and `action=stats` request integrity by default. Statistics
apply to the returned page. Omit `integrity` on a `scan` job to use the original
audit response with an older Host. Scans leave core data and model counters intact.

For explicit FTS repair, submit `action=apply` with the same scope, purpose,
selector, integrity flag, original fingerprint, stable `operation` and
`approved` fact IDs.
For semantic reembedding, submit `action=reembed` with scope, purpose, operation,
route, full semantic profile identity, fact and its original revision. The Host
owns authorization, profile identity, accounting, source checks and idempotency.
The plugin never substitutes a fresh fingerprint after an old approval fails.

A `.started` marker is flushed before dispatch. Restart skips these jobs,
including jobs with no result. Inspect the original operation and resolve its
state before explicitly submitting recovery with the same operation. Changing
an operation to retry an unknown paid attempt is unsupported.

The plugin reads no core database. The operator submits each maintenance job
explicitly. Use `plugin-retained.toml` with a Host supporting `retain` and a
fresh private job directory to bind new reports to their original sources.
The plugin saves the report and its opaque erasure references in the same
atomic write. On a forget request it stops processing, removes the affected
reports and their original jobs, and retains their started markers. An
unreadable or unclassified report keeps the obligation pending. The operator
can start the worker again through the Host after the original watermark is
acknowledged. Previously saved reports require their original classification
before they can be included in this installation.

The tested maintenance scope uses `actor`, `entry`, `methods`, `purposes`,
`write_subject={kind="person",person="<original Person UUID>"}` and the allowed
`embedding_routes` under `[plugins.maintenance.scopes.<scope>]`. A model route
under `[plugins.maintenance.embedding_routes.<route>]` specifies
`provider="openai_compatible"`, `model`, `base_url` and `dimensions`. Use the
actual Person and entry created by the core; UUIDs are not bearer credentials.
The executable test `tests/cases/EXT-036.py` contains the complete loopback fixture.

## Review a rebuild batch

Use `plugin-rebuild.toml` and a dedicated private operator job directory for
rebuild. Its `args` select the rebuild worker and its `erasure_args` let the Host
start that worker in cleanup-only mode when a stopped instance has pending
erasure. The default `plugin.toml` grants the existing quality operations.

Grant `maintenance.history.page`, `maintenance.evidence`,
`maintenance.extract.preview`, `maintenance.extract.apply`,
`maintenance.content`, `llm.complete`, `llm.result` and `forget.owner`.
The Host uses the two `llm.*` grants to authorize the preview's auxiliary
request and read its original structured result. The named maintenance scope
lists the five `maintenance.*` methods for the original Person, entry and
`rebuild` purpose. Install its exact write subject and an auxiliary route with
the same entry, purpose and `maintenance` origin. See the complete policy in
`tests/cases/EXT-034.py`.

Submit an explicit selection as a new `.job` file:

```json
{"action":"rebuild.preview","batch":"november","plan":{"scope":"own","route":"extract","mode":"text_json","sources":[{"event":41,"role":"primary"},{"event":42,"role":"context"}]}}
```

The worker resolves source versions before requesting a Host dry-run. The
result contains the original preview ID and content descriptor.
`rebuild.read` accepts `batch` and `offset` and returns one base64-encoded
page. Use the Host's `next_offset` and `sha256` to read and verify the full
review content before approval.

Submit a reviewed subset under its own operation key:

```json
{"action":"rebuild.apply","batch":"november","preview":"<original preview ID>","operation":"approved-first","approved":[0]}
```

Unselected ordinals remain in review. To recover a crash after dispatch, submit
the same preview, operation and subset in a new job file. The worker persists
the intent first and retrieves the original Core receipt. `rebuild.status`
reports the pending intent and the confirmed ordinals. `rebuild.pause`, `rebuild.resume` and
`rebuild.cancel` accept the batch ID. Pause and cancel take effect between
operator jobs. Cancel closes the batch to further effects.

The rebuild-only worker stops on a Host forget request, removes affected
inbox jobs and results, and invalidates their journals. It preserves fixed
started markers so an old job name stays fenced after erasure. If a journal or
admissible inbox job cannot be classified, the worker clears the sources it can identify
and leaves the Host obligation open. Resolve the unreadable file locally and
restart the worker to settle the original watermark. The separate quality mode
retains its pending-erasure response. Protect the private job directory from
concurrent external writes during cleanup.

The native product fixture uses the local CORE-035 and CORE-050 archives for
the running system, pinned in `tests/fixtures/EXT-034`. Set
`YUKI_CORE035_CANDIDATE` and `YUKI_CORE050_CANDIDATE` to those archives.
Run `python ci/check.py EXT-034 --preparation --out artifacts/EXT-034/product-macos-02`.
The current product build uses its existing alpha.8 SDK pin and negotiates the
rebuild methods against the alpha.21 Host. Publication and additional platform
qualification remain pending.

## Reflect on an authorized event batch

Use `plugin-reflection.toml` with an isolated private job directory. Install a
CORE-035 scope restricted to the original entry, the `reflect` purpose and the
appropriate SELF write subject. The declared auxiliary route must accept the
same entry, purpose and maintenance origin. The explicit event-only mode
accepts up to 16 primary and contextual events from that entry.

```json
{"action":"reflection.run","batch":"november-part-1","plan":{"scope":"own","route":"review","events":[42],"context":[41]}}
```

The worker saves its source versions before requesting a model, retains the
original request and preview IDs, and settles the approved SELF edits once.
Context may inform the model and never serves as primary evidence. A response
with zero actions still receives an apply receipt. After a crash, use the same
batch and plan in a new job file. The same auxiliary call key recovers an
unacknowledged result, while a known request is only observed by ID. Use
`reflection.status` with the batch ID to inspect the local checkpoint.

A source erasure removes matching batch inputs, results and temporary copies.
The batch ID stays fenced.

To include confirmed tool results, install `plugin-reflection-tools.toml` in a
separate private job directory with the same narrow `reflect` policy and add
`maintenance.tool.page` to that scope. Its distinct installation ID lets the
event worker retain the policy revision bound to its original model receipts.
Choose each receipt by its original execution and receipt ID and copy its
complete, ordered `source_ids` from the authorized tool page.

```json
{"action":"reflection.run","batch":"november-tool-1","plan":{"scope":"own","route":"review","tools":[{"execution":"<original execution>","receipt":15,"sources":[42]}]}}
```

A batch may combine primary events, contextual events and primary tool results
up to 16 inputs. The worker checks the exact source set before opening a model
request, freezes each receipt version, and uses the same inputs for preview.
Tool results must fit the Host's complete preview and expose at most 128
original source IDs. Tool evidence cites the original execution and operation.
Erasing any selected source removes the batch checkpoint and fences its ID.

## Schedule reflection for one installed entry

Use `plugin-reflection-schedule.toml` in a dedicated private job directory.
Configure the Host scope and auxiliary route as for event reflection. Create
`reflection-schedule.json` before starting the worker.

```json
{"stream":{"scope":"own","route":"review","entry":"<original Host entry>","after":41},"timezone":"Asia/Shanghai","hours":[4,12,20]}
```

Set `after` to the original internal event cursor for this stream. A fresh
stream can start at zero to include its available history. Each scheduled slot
processes up to 32 batches with one primary event per batch. The worker reads
only the named installed entry and commits the cursor after the Host confirms
the apply receipt, including an empty result. A lost response is recovered
with the same batch and request. A held batch stops the slot and keeps the
cursor until a later configured slot or source erasure. The local journal binds
the scope, route, entry, initial cursor and timezone across restart.

On a Host with reflection admission configured, set `quiet_seconds` and
`max_daily_calls` in `[reflection_budget]` to enforce foreground and daily
request limits. A foreground deferral keeps the original cursor and any
selected batch. The worker resumes within the configured slot after Main is
idle, including after a restart.

Set the top-level `include_tools` option to `true` when the installed Host
supports the `event` filter on `maintenance.tool.page`. Give the scheduled scope
the `maintenance.tool.page` grant. For each event, the worker freezes the
confirmed receipts with their original versions and source IDs before opening
the model. It keeps the same batch if the response is lost. A receipt that
exceeds the readable size, an incomplete source set or more than 15 receipts
holds the batch without advancing the event cursor.

An existing event-only batch completes using its saved selection after upgrade.
The next batch uses the current setting. When rolling back, settle any pending
tool or context batch with the new worker before restarting an older worker on
that journal.

Set `include_context` to `true` on a Host that supports `before` on
`maintenance.history.page`. The scheduler saves up to four earlier event IDs
from the same installed entry with the pending batch. The model can use them
for context. New evidence still requires the primary event or a selected
tool receipt. A retry retains the pending selection and the original cursor.
Cross-entry Person and Space windows need the corresponding Host projection.

## Automatic upkeep

`YUKI_BUNDLED_PLUGINS` declares this package as `memory-upkeep` with
`[plugins.maintenance] automatic = true`. Reflection runs at 04:00, 12:00 and
20:00 and Dream at 05:00 Asia/Shanghai, unless the `MEMORY_SELF_REFLECTION_*`
and `MEMORY_DREAM_*` settings say otherwise. The Host selects the material,
adds it to each model request and applies valid replies without a review. The
calls use the main model and can incur charges. Without a model nothing runs.

Set `MEMORY_DREAM_ENABLED=false` to stop Dream. For reviewed nights, install
`night.schedule` as described below: the automatic Dream then stops. That mode
needs the explicit scopes and routes of the workflow profile. To take changes
back, submit `{"action":"undo","run":"<id>"}` or
`{"action":"undo","operation":<number>}` as a `.job` file. The latest run is
named in `upkeep-dream.last` and `upkeep-reflection.last`.

## Python workflow profile

The same package includes `plugin-workflow.toml` and the files in
`python/`. Use an absolute Python 3.12 program and resolve the final argument
of both argument lists against the installed package. The worker uses the
standard library, Linux advisory locks and the system Asia/Shanghai timezone.
Give it a separate operator-owned directory with mode 0700 in
`YUKI_MEMORY_WORKFLOW_JOBS`. Keep the Rust quality profile for audit, FTS and
reembedding. Disable the historical rebuild and reflection profiles before
transferring work. The Python process locks its queue and never reads a Host DB.

The Host must install an explicit maintenance scope, entry, actor, write subject
and auxiliary route for the selected purposes (`reflect`, `distill`, `dream`).
The Host controls provider access, daily reflection limits, foreground
deferral and actual output token limits. Set route max_output to the deployment's
configured limit, including any existing 4096 override. Pass only selectors in
atomic, uniquely named `.job` files. For example, a new reflection batch uses

```json
{"action":"preview","kind":"reflection","job":"batch-1","scope":"own","route":"review","events":[101]}
```

Review the original Host preview before submitting a separate apply job with
the original job and preview IDs and the approved ordinal list. An empty list
settles an empty choice. A retry uses the same IDs and list in a fresh file.
The worker stores the original request and apply receipt references in
`workflow.sqlite`. Keep this file across upgrades. The Host checks current
visibility and grants on every new commit. `status` reads a checkpoint only.

After a forget request the worker stops normal jobs and keeps its Host session
open to acknowledge all pending erasures. Once the Host confirms no pending
obligations, restart the worker through the Host to resume normal processing.

Transfer a retired queue by submitting `archive` with `rows` and the last
pre-upgrade event ID as `watermark`. The archive saves row fingerprints and
states. It cannot dispatch. A new `episode` plan references the applied
reflection job in its `episode` field and repeats its exact event IDs.
An `import` plan supplies the original paid request ID as `imported` for the
Host to verify. Missing or inaccessible receipts cannot authorize a new call.

An external scheduler can submit `night` or `reflect-batch` with a `plans`
array of preview arguments. The worker rotates scopes and reserves one shared
Dream budget by Shanghai day starting at 05:00. Disabled Dream skips the window.
Use `unread` with `scope` and `route` to obtain plans from committed episodes
after the migration watermark. The worker selects only this workflow's
acknowledged episodes. Retrying a claimed plan requires its original job ID.

To enable automatic model previews, atomically install a private
`night.schedule` file containing an array such as
`[{"scope":"own","route":"review"}]`. This authorizes calls on the selected
Host routes, which can incur charges. The worker checks the most recent
scheduled day at startup and every `MEMORY_DREAM_POLL_SECONDS` (at most
60 seconds). It writes one `scheduled-YYYY-MM-DD.job` review window per day,
rotating scopes and preserving unfinished episode IDs on retry. Review the
matching result before applying anything. Removing the schedule stops future
windows. Existing jobs remain in the queue. Set `MEMORY_DREAM_ENABLED=false`
to disable automatic previews and stop dispatching queued night windows.

For a Host supporting Dream revision 1, add the three methods in
`[dream].methods` to the installation grants and the scope methods. Keep
`maintenance.evidence`, `maintenance.extract.apply` and a write subject.
Submit `dream.begin` with `scope`, `run` and an ordered list of `jobs`. After
review and apply, submit `dream.publish` with the same scope and run and
`status` set to `completed`, `partial_failed` or `failed`. List failed job
IDs in `failed`. The Host transaction determines the publication time and
state-event watermark. After an interrupted reply, resubmit the same settlement.
For `dream.rollback` specify the scope and exactly one `operation` or `run`.
A scoped publication does not publish resident profiles across audiences.

Run `tests/peers/workflow_runtime.py` in the controlled Docker slot with
`--host` pointing to the Rust candidate, `--package` to this package and
`--out` to an evidence directory. The fixture binds a local model peer and
exercises the real Host, worker, original receipts, restarts and erasure.
Add `--dream` to exercise publication and rollback with the new grants.
The fixture records provider billing as untested.
