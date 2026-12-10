# Jobs

`voices.jobs` is each home's one queue of engine work. A job is one request (a preview of one or more saved
voices, a render, one or more designed voices, the review of one recorded or imported take, or the recognition or
alignment of one sent clip) run as ordered stages, one engine call each. The Studio submits all its engine work as
jobs ([its routes](studio-jobs.md)), and so does a DGX Spark's [command line](spark-cli.md); a Mac's CLI runs its
engine in its own process. One request leads to at most one engine call per stage and one output, whatever the disk
does, except where [a restart](#recovery) says otherwise.

| Module | Owns |
| --- | --- |
| `voices.jobs.model` | Job and stage records, wait reasons and the pure moves between states. |
| `voices.jobs.kind` | The contract a request kind implements: capture, the roles and captured files each stage uses, run, publish. |
| `voices.jobs.stages` | Preview, render and design: what each captures at submit, runs per stage and publishes. |
| `voices.jobs.review` | Review: transcribe one decoded take, or keep a supplied transcript, and suggest a voice id. |
| `voices.jobs.recognition` | Transcribe and align: recognize, or place supplied words in, one sent clip decoded to 16 kHz; the output is the Mac's result document, naming the clip by its file name. |
| `voices.jobs.takes` | Kept preview and review takes and their once-only publication. |
| `voices.jobs.room` | The room kept for takes, results and receipts: admission, reservations held until a record commits, removal of the oldest ended jobs. |
| `voices.jobs.retire` | Removing a job in steps that a stop at any point leaves resumable. |
| `voices.jobs.receipts` | The receipt a job removed to make room leaves for its client key. |
| `voices.jobs.store` | One folder per job, written so that a crash never leaves half a record. |
| `voices.jobs.book` | The runner's jobs in memory and on disk; every change wakes waiters. It settles a submission whose write raised, holds a cancel the store cannot record and keeps one record per client key. |
| `voices.jobs.aside` | What a start reports and leaves as it is: unreadable records, set-aside copies, unfinished publications. |
| `voices.jobs.runner` | `JobRunner`: submit, cancel, the queue and recovery. |
| `voices.jobs.stage_runner` | One attempt at a stage: worker, engine call, take and publication; it keeps an engine call's outcome the store refused until it can record it. |
| `voices.jobs.loop` | The queue's background thread, and its pause while the store cannot record progress. |
| `voices.jobs.lane` | The `Lane` protocol a DGX Spark service implements, and `Attempt`; the Mac passes no lane. |
| `voices.jobs.latch` | The latch that orders a cancel with each dispatch, and the engine every stage is handed. |

## Submitting

`submit(request, client_key=...)` is idempotent by client key (1 to 128 letters, digits, `_`, `.`, `:` or `-`,
starting with a letter or digit). The same key with the same request, compared by a digest of its canonical JSON,
returns the job it already made, whether that job waits, runs or has ended and is still kept, or, once
[removed to make room](studio-jobs.md#kept-takes) before its time, as it ended (its key's receipt). The same key with
another request is refused with `job_key_conflict` and queues nothing. Submissions of one key take turns; other keys
do not wait for them. A submission whose write raised may still have made its job (its folder renamed into place
before a flush failed): before any new id, the key's next submission, in this process or after a restart, flushes
and returns that job, or clears what it left hidden and makes one. Until then it holds its place and its room.

A job captures at submit everything its stages use. A speech stage keeps the voice's record and the reference WAV
it read (`ref-<sha256>.wav` in the job folder) with the resolved language and model pin, so it speaks with what the
caller saw even if the voice is replaced or deleted before it runs. A design row is validated and checked against
the library. A voice or row that cannot be captured becomes a `failed` stage carrying its error while the others
run; a request that is invalid as a whole (blank text, no voices, no rows, an alignment language the home's engine
cannot split into words) is refused and nothing is queued. A captured file goes once no stage left to run reads it.

## States and reasons

A job is `queued`, `running`, `publishing`, then `done`, `failed` or `cancelled`; a stage is `pending`, `running`,
`publishing`, then `done`, `failed` or `cancelled`. Each records `since`, when it entered its state. A job ends when
every stage has ended: `cancelled` if any stage was, else `failed` if any failed, else `done`. Each change raises
the job's `revision`; `wait(job_id, timeout, revision=...)` returns at the next change, when the job ends, or at
the timeout. A revision never comes back with other content, across restarts too: a shown reason or a held cancel
raises it in memory only, at most `GAP - 1` (2^20 - 1) past the record (past that a reason is not shown and a hold is
refused until the job records again), and loading adds `GAP` to every revision. Reading or following jobs never
waits for a record being flushed: it answers with the last recorded view.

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
On the DGX Spark each stage first proves the store writes (`JobStore.probe()`), so a store that cannot write pauses
the queue before any worker is asked for, then runs `lane.ensure_worker(attempt)` and
`lane.call(attempt, engine_call)`; on the Mac the engine call runs directly on the runner's thread. Either way the
stage gets an engine that asks its attempt's latch as each call enters it ([Cancelling](#cancelling)). Its WAV is
written to `stage-<index>.wav`, its digest kept in the record. A kind that publishes (render, design) then records
the stage `publishing` and publishes it through `voices.store.publication` as `<job_id>.<index>` with
`keep_receipt=True`, records the result (the render's WAV and sidecar names, or the voice id), and forgets the
receipt. A preview or review publishes nothing itself: its take and draft stay in the job (`stage_audio`) until a
person [publishes it once](studio-jobs.md#kept-takes). A stage whose input needs no model (a review given its
transcript) skips the lane.

`step()` runs one stage on the caller's thread and returns False once nothing waits; `start()` and `close()` run
the queue on one background thread. A failed engine call fails its stage (its message cut to 2,000 characters)
and the job's later stages still run.

A failure to record progress (a full disk, a folder made unwritable) anywhere in a job's path pauses the queue instead
of ending that thread, and so do outputs or a library that refuse a publication's write, and a stage's publication that
committed and cannot be finished yet; only the engine's own failure fails a stage, a take or a result past the [room
kept for takes](studio-jobs.md#kept-takes) or [a receipt's bound](#store), or a publication that, once settled,
published nothing ([receipts](publication.md#receipts)). `stall` then keeps since when and why, naming the folder that
refused, in words for a person; every job not ended shows it, and the lane hears `idle()`. Every 5 seconds the thread
proves the store writes again before any lane or engine work, then carries on from what each job last recorded, as a
restart would, with one difference: an engine call's outcome (its take, or its failure) that the store refused is kept
in memory, and recorded without the engine running again. A stage recorded `publishing` publishes again under its id and
gets the first publication back; any other stage whose outcome was neither recorded nor kept returns to `pending`; a
published stage never runs twice. A refused write leaves no part of a take on disk. Nothing restarts the thread; it
never stops before `close()`.

## The lane

| Method | Called | Contract |
| --- | --- | --- |
| `ensure_worker(attempt)` | before each stage | Return once a worker serving `attempt.roles` is ready, reporting each wait through `attempt.wait(code, text, holder)`. Any other error fails the job's remaining stages. |
| `call(attempt, fn)` | once per stage | Run the engine call on that worker, asking `attempt.admit()` before each thing it sends and sending nothing once refused; end the call under way and raise once `attempt.cancelled` is set. |
| `idle()` | when the queue empties or pauses | Start the quiet period after which an idle worker is let go. |
| `release_now()` | on request | Let an idle worker go at once; while a job runs, once the queue empties. |
| `stop()` | from `close()` | End the attempt in hand with `LaneInterruption("service_restarted")` and take no other: the service is stopping. |

A person's cancel reaches the lane through the attempt's latch alone. It orders permission to dispatch, nothing
more physical: after `cancel()` returned, no new dispatch is permitted for that attempt; a dispatch permitted just
before the cancel may still enter the engine just after it. That is a call under way ([Cancelling](#cancelling)).
`admit(halt=None)` returns the dispatch it permits, or None once cancelled; `withdraw(dispatch)` ends it; an attempt permits one dispatch at a time. A halt given with a dispatch
(what ends it from outside) runs at most once, only after the cancel's caller has left the job's lock, and never for
a later dispatch: a delayed cancel finds it withdrawn. The cancelled state lives in the latch: `attempt.cancelled` is
read or waited on, and only `attempt.cancel()` sets it. A service stop is not a person's cancel: the DGX Spark's lane
latches the attempt in hand so nothing more is sent, and the stage returns to the queue while the job stays
uncancelled.

Either blocking method may raise `LaneInterruption(code, text, holder)`: the stage never produced output, so it
returns to `pending`, the job queues with that reason, and the next attempt runs the engine call again. Reports
reach the job only before its engine call starts; `attempt.wait` never writes, so it never raises a store fault.
The queue can pause right after `ensure_worker` or `call` returns, on a record the store refuses: the lane then
hears `idle()` with its worker bound. Once the store writes again, a kept outcome is recorded with neither method
called; any other stage starts a new attempt. The DGX Spark's lane is [`SlotLane`](spark-lane.md).

## Cancelling

- A queued job, or one between stages, ends at once: stages that had not run are cancelled, published ones stay
  `done`.
- While a stage waits for its worker or prepares its call, the cancel is recorded and the attempt's latch refuses
  the engine call: no engine sees it, for any kind of job.
- A call permitted just before the cancel is under way: the DGX Spark's lane ends its worker; on the Mac the MLX call
  runs to its end and its take is discarded. Nothing it produced is published.
- While a stage publishes, the publication finishes and the stage is `done`; later stages are cancelled. A job whose
  last stage was publishing ends `done` with `cancel_requested`.
- A cancel the store cannot record (a full disk, a paused queue) is held in memory (`held`): the job shows it at once,
  asks for no worker and runs no engine call while this process lives. Each step records the held cancels first,
  so nothing runs before they are recorded. A restart before then forgets them ([Recovery](#recovery)).
- A take a pause left unrecorded (its stage still `running`) is removed as soon as the cancel is recorded.

## Store

`<root>/<job_id>/job.json` is the record, where a job id is the first 16 hex digits of its client key's SHA-256 (its
mark) and 16 random ones; beside it are the captured files and stage outputs, each read back only while its bytes match
the recorded digest. A new job appears in one rename of a hidden folder (`.new-<id>`) and a record is replaced by
renaming a hidden temporary over it. A job is removed in steps: one removed to make room first records each take intent
its journal shows published and forgets the rest (it stays while a journal cannot say), then writes its key's receipt
(`.receipt-<id>.json`); the folder is renamed `.gone-<id>` and the book forgets the job; once that rename is flushed,
every receipt its publications left (`<job>` and `<job>.…` in the library's and the outputs' journals) is settled as at
start and dropped, then its files go. A stop or a refusal at any step leaves either the job with its receipts or a
`.gone-` folder that the next purge, submission or start finishes, so no retried export publishes a second pair. A
receipt, written or read, holds at most 8 MiB (`MAX_RECEIPT_BYTES`): a kept job whose record could pass it, with room
for each unended stage to fail, is refused (`invalid_input`) at submit or fails before its take, result or intent is
kept; one kept before that bound goes only once its time is up. Every change goes through `voices.store.durable` only,
on both homes; the Mac Studio's store outlives the Studio ([where](studio-jobs.md#store-and-restart)). A record is
flushed before it is shown, and each file it names is flushed before it. Two steps flush no folder of their own: a
take's or an intent's WAV is named durably by the folder flush of the record saved next beside it (until then the stage
reads `running` and a restart discards the WAV; this relies on the file system committing one folder's changes in order,
as APFS and ext4 do), and a captured file no stage reads again is removed unflushed (a start removes it again). A
one-voice preview flushes nine times: four at submit (its reference, its record, its folder, the root), two as it starts
running, one for its take and two as it ends (`tests/test_publication_effects.py`).

## Recovery

Constructing a runner first finishes or undoes the publications a stop left in its library and outputs
([publication](publication.md#start)), then recovers its store, before anything else can reach it. Each job not
ended is in one of four places, and a start does exactly this:

1. **Waiting**: kept, in its order, showing `service_restarted`.
2. **Running** (a stage `running`): the stage never reached `publishing`, so it is proven unpublished. Its staged
   output is discarded and the stage runs again: its engine may run twice for one request, and an outcome held only
   in memory is lost. The job counts the interruption (`interruptions` in its record); the second start that finds
   it running fails it with `job_interrupted` ("Voices stopped twice while this job was running, so it did not run
   it a third time. Submit it again to try once more."). A cancel recorded before the stop cancels it instead.
3. **Publishing**: reconciled under the same id and receipt, with no new synthesis: the kept receipt returns the
   first publication, or the journal finishes or undoes the interrupted one and the stage publishes its staged take;
   a save the journal [refused](publication.md#refused-saves) (its voice changed after it committed) fails the stage
   with that refusal and replaces nothing. A recorded cancel does not undo it, and it is not an interruption. When
   its outputs or library still refuse the write, or its publication committed and cannot be finished yet, it stays
   `publishing` and the queue publishes it once it can.
4. **A cancel held in memory** because the store could not write: once that process died, nothing is promised
   either way. The restart does not know of it, the job comes back as last recorded (1 or 2 above) and may run; the
   page and the command line say so where they report the cancel held. A store that still cannot write fails the
   restart's recovery instead.

Receipts left by ended stages (`done`, or `failed` with a save's refusal) are dropped. Ambiguous work fails closed. Of a
key's folders and receipt only the furthest along counts, else the first submitted: before anything runs, every other
folder is renamed `.copy-<id>` and that rename flushed, so it never runs, even when the key's receipt counts. Each such
copy, each record or key receipt that cannot be read, and each publication the start had to leave is listed in
`problems` (its place and, in plain words, why and what to do) while it is there, and left untouched; as a job id begins
with its client key's mark ([Store](#store)), an unreadable record's or receipt's key submits nothing
(`job_record_damaged`, naming it) until it is removed. A staged take or captured file whose bytes no longer match fails
its stage with `job_record_damaged`; a `publishing` stage's own publication is settled first, so it is `done` when that
was published, and otherwise its message says that nothing of it was published.

Ended jobs are kept for 24 hours (`KEEP_ENDED`), then removed ([Store](#store)) at start or when the queue empties;
their client key may then submit a new job. A key's receipt is kept as long, never less: at `JobLimits.receipts` (1,024)
only jobs whose time is up make room, and new work is refused. No publication receipt outlives its job, even one left by
a crash between publishing a take and recording it; a hidden job whose receipts cannot be settled yet waits.

A write the store refuses outside the queue (a submit, a take's export or save) changes nothing and is refused with
`JobStoreUnwritableError` (`job_store_unwritable`), saying where Voices cannot save and what to do; a cancel is held
instead ([Cancelling](#cancelling)).
