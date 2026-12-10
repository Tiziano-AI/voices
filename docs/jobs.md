# Jobs

`voices.jobs` is each home's one queue of engine work. A job is one request (a preview of one or more saved
voices, a render, one or more designed voices, or the review of one recorded or imported take) run as ordered
stages, one engine call each. The Studio submits all its engine work as jobs ([below](#the-studio-on-jobs)); the
CLI does not yet.

| Module | Owns |
| --- | --- |
| `voices.jobs.model` | Job and stage records, wait reasons and the pure moves between states. |
| `voices.jobs.kind` | The contract a request kind implements: capture, the roles each stage needs, run, publish. |
| `voices.jobs.stages` | Preview, render and design: what each captures at submit, runs per stage and publishes. |
| `voices.jobs.review` | Review: transcribe one decoded take, or keep a supplied transcript, and suggest a voice id. |
| `voices.jobs.takes` | Kept preview and review takes, their once-only publication and the bounds on what is kept. |
| `voices.jobs.store` | One folder per job, written so that a crash never leaves half a record. |
| `voices.jobs.book` | The runner's jobs in memory and on disk under one lock; every change wakes waiters. It holds a cancel the store cannot record and names the job folders it cannot act on. |
| `voices.jobs.runner` | `JobRunner`: submit, cancel, the queue and recovery. |
| `voices.jobs.stage_runner` | One attempt at a stage: worker, engine call, take and publication; it keeps a take the store refused until it can store it. |
| `voices.jobs.loop` | The queue's background thread, and its pause while the store cannot record progress. |
| `voices.jobs.lane` | The `Lane` protocol a DGX Spark service implements; the Mac passes none. |

## Submitting

`submit(request, client_key=...)` is idempotent by client key (1 to 128 letters, digits, `_`, `.`, `:` or `-`,
starting with a letter or digit). The same key with the same request, compared by a digest of its canonical JSON,
returns the job it already made, whether that job waits, runs or has ended and is still kept. The same key with
another request is refused with `job_key_conflict` and queues nothing.

A job captures at submit everything its stages use. A speech stage keeps the voice's record and the reference WAV
it read (`ref-<sha256>.wav` in the job folder) with the resolved language and model pin, so it speaks with what the
caller saw even if the voice is replaced or deleted before it runs. A design row is validated and checked against
the library. A voice or row that cannot be captured becomes a `failed` stage carrying its error while the others
run; a request that is invalid as a whole (blank text, no voices, no rows) is refused and nothing is queued.

## States and reasons

A job is `queued`, `running`, `publishing`, then `done`, `failed` or `cancelled`; a stage is `pending`, `running`,
`publishing`, then `done`, `failed` or `cancelled`. Each records `since`, when it entered its state. A job ends when
every stage has ended: `cancelled` if any stage was, else `failed` if any failed, else `done`. Each change raises
the job's `revision`; `wait(job_id, timeout, revision=...)` returns at the next change, when the job ends, or at
the timeout.

A queued job carries a `reason`: `code`, `text`, `holder` (who holds what it waits for, when known) and `since`,
when it began waiting for that reason. Repeating the same code keeps `since`. A reason is shown, never recorded: a
restart gives every queued job `service_restarted` anyway, so a lane's report writes nothing and a full disk cannot
end it.

| Code | Set by | Meaning |
| --- | --- | --- |
| `behind_job` | submit | Jobs submitted earlier run first. |
| `service_restarted` | recovery, the lane | The runner restarted, or a DGX Spark service stopping ended its attempt; the job waits to run again. |
| `slot_wait`, `memory_short`, `stepping_aside`, `dgx_handover`, `grant_unsettled`, `loading_model` | the lane | Why its worker is not ready yet, or why the lane ended an attempt (the stage then runs again). |

## Running

The runner works one job at a time in submit order and runs all of a job's stages before the next job starts.
On the DGX Spark each stage is `lane.ensure_worker(attempt)` then `lane.call(attempt, engine_call)`; on the Mac the
engine call runs directly on the runner's thread. Its WAV is written to `stage-<index>.wav`, its digest kept in the
record. A kind that publishes (render, design) then records the stage `publishing` and publishes it through
`voices.store.publication` as `<job_id>.<index>` with `keep_receipt=True`, records the result (the render's WAV and
sidecar names, or the voice id), and forgets the receipt. A preview or review publishes nothing itself: its take
and draft stay in the job (`stage_audio`) until a person [publishes it once](#kept-takes). A stage whose input
needs no model (a review given its transcript) skips the lane.

`step()` runs one stage on the caller's thread and returns False once nothing waits; `start()` and `close()` run
the queue on one background thread. A failed engine call fails its stage and the job's later stages still run.

A failure to record progress (a full disk, a folder made unwritable) anywhere in a job's path, storing its take
included, pauses the queue instead of ending that thread; only the engine's own failure fails a stage. `stall` then
keeps since when and why, in words for a person, every job not ended shows it, and the lane hears `idle()`. Every 5
seconds the thread proves the store writes again (`JobStore.probe()`) before any lane or engine work, then carries
on from what each job last recorded, as a restart would: a stage recorded `publishing` publishes again under its id
and gets the first publication back; a take the store refused, kept in memory meanwhile, is stored without speaking
again; any other stage whose result was never recorded returns to `pending` and runs its engine call again; a
published stage never runs twice. A refused write leaves no part of a take on disk. Nothing restarts the thread; it
never stops before `close()`.

## The lane

| Method | Called | Contract |
| --- | --- | --- |
| `ensure_worker(attempt)` | before each stage | Return once a worker serving `attempt.roles` is ready, reporting each wait through `attempt.wait(code, text, holder)`. Any other error fails the job's remaining stages. |
| `call(attempt, fn)` | once per stage | Run the engine call on that worker; end it and raise once `attempt.cancelled` is set. |
| `idle()` | when the queue empties or pauses | Start the quiet period after which an idle worker is let go. |
| `release_now()` | on request | Let an idle worker go at once; while a job runs, once the queue empties. |
| `stop()` | from `close()` | End the attempt in hand with `LaneInterruption("service_restarted")` and take no other: the service is stopping. |

Either blocking method may raise `LaneInterruption(code, text, holder)`: the stage never produced output, so it
returns to `pending`, the job queues with that reason, and the next attempt runs the engine call again. Reports
reach the job only before its engine call starts; `attempt.wait` never writes, so it never raises a store fault.
The queue can pause right after `ensure_worker` or `call` returns, on a record the store refuses: the lane then
hears `idle()` with its worker bound. Once the store writes again, a kept take is stored with neither method
called; any other stage starts a new attempt. The DGX Spark's lane is [`SlotLane`](spark-lane.md).

## Cancelling

- A queued job, or one between stages, ends at once: stages that had not run are cancelled, published ones stay
  `done`.
- While the lane waits for a worker or runs the call, `attempt.cancelled` is set and the lane ends the attempt;
  nothing it produced is published.
- During an MLX call on the Mac the call runs to its end and its take is discarded.
- While a stage publishes, the publication finishes and the stage is `done`; later stages are cancelled. A job whose
  last stage was publishing ends `done` with `cancel_requested`.
- A cancel the store cannot record (a full disk, a paused queue) is held in memory (`held`): the job shows it at once,
  asks for no worker and runs no engine call while this process lives. Each step records the held cancels first,
  so nothing runs before they are recorded. A restart before then forgets them, and the job comes back as last
  recorded: queued with `service_restarted`, or its interrupted stage requeued. A store that still cannot write
  fails the restart's recovery instead.
- A take a pause left unrecorded (its stage still `running`) is removed as soon as the cancel is recorded.

## Store

`<root>/<job_id>/job.json` is the record, where a job id is the first 16 hex digits of its client key's SHA-256
(its mark) and 16 random ones; beside it are the captured references and stage outputs, each read back
only while its bytes match the recorded digest. A new job appears in one rename of a hidden folder, a record is
replaced by renaming a hidden temporary over it, and a removed job is renamed hidden before its files go. Every
step is flushed, through `voices.store.durable` only, on both homes; the Mac Studio's store outlives the Studio
([where](#store-and-restart)).

## Recovery

Constructing a runner recovers its store before anything else can reach it:

- A `publishing` stage is published again under the same id: the kept receipt returns the first publication, or the
  journal finishes or undoes the interrupted one and the stage publishes its staged take. Its engine call never
  runs again, even if the job was cancelled.
- A `running` stage never reached `publishing`, so it is proven unpublished: its output is removed and it returns
  to `pending`. The job queues with `service_restarted` unless a cancel was requested, which cancels it.
- Queued jobs keep their order and show `service_restarted`. Receipts left by `done` stages are dropped.
- Ambiguous work fails closed. A record that cannot be read is listed in `problems` (its folder and, in plain words,
  why and what to do) while its folder is there, and the folder is left untouched; as a job id begins with its client
  key's mark ([Store](#store)), that key submits nothing (`job_record_damaged`, naming the folder) until the folder
  is removed. A staged take or captured reference whose bytes no longer match fails its stage with `job_record_damaged`; for a
  `publishing` stage the message says that whether publication happened is unknown and where to look.

Ended jobs are kept for 24 hours after they end (`KEEP_ENDED`), then removed at start or when the queue empties;
their client key may then submit a new job. A job goes only after every receipt it may have left (`<job>` and
`<job>.…` in the library's and the outputs' journals) is settled as at start and dropped, so none outlives it, even
one left by a crash between publishing a take and recording it; a job whose receipts cannot be settled yet stays.

A write the store refuses outside the queue (a submit, a take's export or save) changes nothing and is refused with
`JobStoreUnwritableError` (`job_store_unwritable`), saying where Voices cannot save and what to do; a cancel is held
instead ([Cancelling](#cancelling)).

## The Studio on jobs

`voices ui` runs one `JobRunner` on the Mac's engine; `voices.edge.job_routes` is its HTTP face and
`voices.edge.job_views` shapes what it shows. Nothing else in the Studio reaches a model.

| Route | Contract |
| --- | --- |
| `POST /api/jobs/{preview,render,design}` | `{client_key, request}`; 202 with the job's view. A compare is one preview job, a stage per voice; a prompt-pack run is one design job over the rows `POST /api/design/pack` parsed. |
| `POST /api/jobs/review` | Multipart take with `client_key`, language, review policy and optional transcript, name and voice id; 202. |
| `GET /api/jobs/{id}` | The view; with `wait` (at most 25 s) and `revision`, it answers at the next change or end. |
| `GET /api/jobs` | Kept jobs (`active=true`: unended); with `watch=<id>:<revision>,...` and `wait`, it answers once any watched job changed or is gone. Either wait also answers once the queue's pause differs from `stalled=true` or `false`, what the caller last saw: a pause records nothing, so no revision shows it. |
| `POST /api/jobs/{id}/cancel` | Cancels per [Cancelling](#cancelling); returns the view, `cancel_held` while the cancel is held. |
| `GET /api/jobs/{id}/stages/{i}/audio` | A kept take, whole or for one byte `Range` (206, or 416 past its end). |
| `POST /api/jobs/{id}/stages/{i}/export` | Publishes a preview take to the outputs once. |
| `POST /api/clone/save` | `{review_job_id, voice_id, name, transcript, overwrite}`: publishes a finished review's take as a voice once. |
| `GET /api/service`, `POST /api/service/release` | Home, version, loaded source digest, library, outputs, queue counts, the pause (`queue.stalled`: `since`, `text`, or null), held cancels (`queue.cancels_held`) and the kept job folders the queue does not act on (`queue.problems`: `folder`, `text`); release gives the accelerator back once idle (the Mac has none to give). |

A view carries `state`, `revision`, `cancel_requested`, `reason` (a queued job's, or `queue_stalled` with the
pause's text on every job not ended while the queue is paused), `ahead` (unended jobs submitted before it) and
`observed_at`, the Studio's clock, so the page shows how long a job has waited without trusting its own clock. A
stage carries what its kind produced (`clip`, `artifact`, `voice_id` or `review`) or `error {code, message}` with
the product error's code, such as `input_conflict`, `voice_already_exists` or `generation`. More than 64 unended
jobs is 429 `JobQueueFullError`, an unknown job 404, a client key reused for another request 409, a change the store
cannot record 503 `JobStoreUnwritableError`.

Waits poll the runner on the event loop, so watching pages hold no worker thread, and end when the browser leaves.
A browser opens about six connections to one host, so `web/src/lib/jobs.ts` keeps one watch for all of a page's
jobs, shows a banner while it cannot reach the Studio, naming the home's way to bring it back (on the Mac, running
`voices ui` again), and retries after 1, 2 and then every 5 seconds; the first ask after that answers at once.
A 502, 503 or 504 whose body is not the Studio's `{error_code, detail}` comes from a proxy in front of it (the DGX
Spark's public hostname while its service restarts) and counts as lost too: the page keeps following, retries and
sends owed cancels again. The Studio's own 503 always carries that envelope and stays a refusal.

The page shows a queued job's reason, and from 5 seconds on how long it has waited, with **Cancel**, wherever the
job was started. While a job starts, runs or saves, it says so and what **Cancel** does then on this home: on the
Mac the step under way finishes and is thrown away, on the DGX Spark its worker stops at once, and a save under way
finishes and is kept; nothing after it runs. While the queue is paused, one banner gives the pause's text and each job says it is paused, still
with **Cancel**. Closing a panel, choosing another voice, removing a board card or clearing the board cancels the jobs
it started. Until the Studio records a cancel, a banner (also inside the creation dialog) says what it owes: held
cancels, which the watch follows and sends again to a Studio that restarted and forgot them while the page is open;
a cancel that could not reach the Studio, sent again until it does; or one refused, until dismissed. A refused submit
shows its detail where it was asked for, and in full above the board when the Studio takes no new work (429, 503).
The kept job folders the queue does not act on are named in a banner, read once as the page loads.

### Kept takes

Preview takes and review recordings stay in the store after their job ends, playable and publishable once on a
person's word: an export (`<job>.<stage>.export`) or a clone save (`<job>.<stage>.save`). The stage records what was
published with the request's digest, so a repeat returns that pair or voice, after a restart too, and another
request against a spent take is refused. Before publishing, the stage records the intent under that purpose: the
exact record (a voice with its creation time) and its WAV, kept as `<purpose>-<index>.wav` when it is not the take
itself. A repeat after a crash publishes exactly that again and the receipt answers it, so the take ends published
once; another request replaces a waiting intent only while `publication.published` shows nothing went out. A cancelled job's takes are never published. At most 128 such jobs and
512 MiB are kept (`JobLimits`): a new preview or review first removes the oldest ended ones past the bounds and is
refused with `job_queue_full` while unended ones fill them. Ended jobs still go after 24 hours.

A review upload is decoded within its request, in a [spool attempt](audio-inference.md#browser-uploads) that ends
with the request; only the decoded WAV joins the job, under the bounds above.

### Store and restart

Each library and outputs pair has one store, `~/.local/state/voices/studio/<pair>/jobs`, where `<pair>` is the first
16 hex digits of the SHA-256 of both resolved paths. The folder must be private to the user. The Studio holds
`studio.lock` there with `flock` while it runs, so a second Studio on the same pair is refused with `studio_in_use`;
the lock goes with the process. A restart recovers per [Recovery](#recovery): queued work runs again, published
stages never do, and kept takes stay exportable. An open page keeps following its jobs by id across the restart.
