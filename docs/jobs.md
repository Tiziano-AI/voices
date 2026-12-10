# Jobs

`voices.jobs` is each home's one queue of engine work. A job is one request (a preview of one or more saved
voices, a render, or one or more designed voices) run as ordered stages, one engine call each. Nothing in the CLI
or the Studio submits jobs yet; their routes and commands are to be built on this contract.

| Module | Owns |
| --- | --- |
| `voices.jobs.model` | Job and stage records, wait reasons and the pure moves between states. |
| `voices.jobs.stages` | The request kinds: what each captures at submit, runs per stage and publishes. |
| `voices.jobs.store` | One folder per job, written so that a crash never leaves half a record. |
| `voices.jobs.book` | The runner's jobs in memory and on disk under one lock; every change wakes waiters. |
| `voices.jobs.runner` | `JobRunner`: submit, cancel, the queue and recovery. |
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
when it began waiting for that reason. Repeating the same code keeps `since`.

| Code | Set by | Meaning |
| --- | --- | --- |
| `behind_job` | submit | Jobs submitted earlier run first. |
| `service_restarted` | recovery | The runner restarted; the job waits to run again. |
| `slot_wait`, `memory_short`, `stepping_aside`, `grant_unsettled`, `loading_model` | the lane | Why its worker is not ready yet. |
| `dgx_handover` (or any code above) | the lane | It ended an attempt; the stage runs again. |

## Running

The runner works one job at a time in submit order and runs all of a job's stages before the next job starts.
On the DGX Spark each stage is `lane.ensure_worker(attempt)` then `lane.call(attempt, engine_call)`; on the Mac the
engine call runs directly on the runner's thread. Its WAV is written to `stage-<index>.wav`, its digest kept in the
record. A kind that publishes (render, design) then records the stage `publishing` and publishes it through
`voices.store.publication` as `<job_id>.<index>` with `keep_receipt=True`, records the result (the render's WAV and
sidecar names, or the voice id), and forgets the receipt. A preview publishes nothing: each take and its
generation-time draft stay in the job for the caller (`stage_audio`).

`step()` runs one stage on the caller's thread and returns False once nothing waits; `start()` and `close()` run
the queue on one background thread. A failure to record progress stops that thread and is kept in `fault`. A
failed engine call fails its stage and the job's later stages still run.

## The lane

| Method | Called | Contract |
| --- | --- | --- |
| `ensure_worker(attempt)` | before each stage | Return once a worker serving `attempt.roles` is ready, reporting each wait through `attempt.wait(code, text, holder)`. Any other error fails the job's remaining stages. |
| `call(attempt, fn)` | once per stage | Run the engine call on that worker; end it and raise once `attempt.cancelled` is set. |
| `idle()` | when the queue empties | Start the quiet period after which an idle worker is let go. |
| `release_now()` | on request | Let an idle worker go at once; while a job runs, once the queue empties. |

Either blocking method may raise `LaneInterruption(code, text, holder)`: the stage never produced output, so it
returns to `pending`, the job queues with that reason, and the next attempt runs the engine call again. Reports
reach the job only before its engine call starts.

## Cancelling

- A queued job, or one between stages, ends at once: stages that had not run are cancelled, published ones stay
  `done`.
- While the lane waits for a worker or runs the call, `attempt.cancelled` is set and the lane ends the attempt;
  nothing it produced is published.
- During an MLX call on the Mac the call runs to its end and its take is discarded.
- While a stage publishes, the publication finishes and the stage is `done`; later stages are cancelled. A job whose
  last stage was publishing ends `done` with `cancel_requested`.

## Store

`<root>/<job_id>/job.json` is the record; beside it are the captured references and stage outputs, each read back
only while its bytes match the recorded digest. A new job appears in one rename of a hidden folder, a record is
replaced by renaming a hidden temporary over it, and a removed job is renamed hidden before its files go. The DGX
Spark's store is `durable`, flushing every step; the Mac keeps jobs in a temporary folder for the life of its Studio
and skips the flushes. Both write only through `voices.store.durable`.

## Recovery

Constructing a runner recovers its store before anything else can reach it:

- A `publishing` stage is published again under the same id: the kept receipt returns the first publication, or the
  journal finishes or undoes the interrupted one and the stage publishes its staged take. Its engine call never
  runs again, even if the job was cancelled.
- A `running` stage never reached `publishing`, so it is proven unpublished: its output is removed and it returns
  to `pending`. The job queues with `service_restarted` unless a cancel was requested, which cancels it.
- Queued jobs keep their order and show `service_restarted`. Receipts left by `done` stages are dropped.
- Ambiguous work fails closed. A record that cannot be read is listed in `problems` and its folder left untouched. A
  staged take or captured reference whose bytes no longer match fails its stage with `job_record_damaged`; for a
  `publishing` stage the message says that whether publication happened is unknown and where to look.

Ended jobs are kept for 24 hours after they end (`KEEP_ENDED`), then removed at start or when the queue empties;
their client key may then submit a new job.
