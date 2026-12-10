# DGX Spark lane

On the DGX Spark, `voices.spark.lane.SlotLane` is the job runner's [lane](jobs.md#the-lane). It holds the host's
GPU slot for one worker at a time: it records a grant, asks the host for the slot with it, starts the
[worker](spark-worker.md) only once admitted, binds that worker and opens its barrier only once the bind is
admitted, loads the roles a job needs and runs the job's calls on it. While the queue is idle it ends the worker,
reaps it and releases the grant until the host confirms. The [GPU slot](spark-slot.md) page owns the host's
command, its replies, the grant record and its settle.

## What it is built from

| Part | Module | What it gives the lane |
| --- | --- | --- |
| `SlotCli` | `voices.spark.slot_cli` | One bounded `gpu-slot` call: `Admit`, `Wait`, `Refuse`, `Released`, `SlotStatus` or `SlotUncertain`. |
| `Grants` | `voices.spark.grant` | The grant record under the held service lock: `recorded()`, `record()`, `settle(record, within)`. |
| `WorkerSetup` | `voices.spark.lane_setup` | The engine interpreter, the worker's private root, the hub folder of pinned snapshots, the lock's descriptor; `start()` and `load(role)`. |
| `Memory` | `voices.spark.memory` | `read()` of `MemTotal`, `MemAvailable`, OOM kills and pages swapped out; `MemoryProbe` reads `/proc`. |
| `LaneClock` | `voices.spark.lane_setup` | `now()` and `wait(event, seconds)`; `MonotonicClock` in the service. |
| `jitter` | | The draw of the next ask's delay, `random.uniform` in the service. |
| `LaneSettings` | `voices.spark.lane_setup` | The cadences and bounds below. |

`SlotLane(cli, grants, setup, memory, *, clock=None, settings=None, jitter=random.uniform)` reads the record at
once: a grant found there belongs to an earlier service, so the lane starts in `settling`.

## Phases

| `phase` | Meaning |
| --- | --- |
| `idle` | No grant recorded, no worker. |
| `asking` | A grant recorded and asked for, not admitted yet; kept across the host's waits and unclear answers. |
| `bound` | A worker bound to the grant, its barrier open, some roles loaded. |
| `settling` | A grant to give back: any worker is ended and reaped first, then `release` until `released`. |

The steps of one `ensure_worker(attempt)`, each one only after the one before:

1. While `settling`: end any worker not yet reaped, then release once; unless confirmed, the job shows
   `grant_unsettled` with the host's words and the release goes again 10 s later. No grant is recorded and no
   worker starts meanwhile.
2. Before a new grant: the job's roles must fit in `MemTotal`, or the job fails (`memory_insufficient`) with
   nothing recorded or sent.
3. Record the grant (`voices-<uuid4>`) durably, then `reserve` with it.
   - `wait`: the job shows the host's reason (`slot_wait`; after `gpu_in_use` one `status` names the studio
     holding the GPU, if it is one) and the same grant is asked again 10 to 20 s later.
   - An unclear answer (`SlotUncertain`): no worker; the same grant is asked again 10 to 20 s later. The host
     treats a repeat of the same grant from the same service as the same request.
   - `refuse`: the job fails (`slot_refused`) and the grant is settled.
4. Admitted: `MemAvailable` must hold Torch, the first role's load peak and the host's floor. If not, the grant is
   released with no worker started (`memory_short`), which counts as a wait for the cadence.
5. Start the worker behind its barrier (`loading_model`), then bind it.
   - `admit`: open the barrier; the worker's `ready` gives the results' runtime identity.
   - `wait` `host_changing`: the bind goes again every 2 s while the next would go within 10 s of the first
     (6 binds at most), the worker still behind its barrier.
   - Any other answer, or the last `host_changing`: the worker is ended and reaped behind its barrier, then the
     grant is released; a `refuse` fails the job, anything else waits 10 to 20 s and asks with a new grant.
6. Before each load, `MemAvailable` must hold that role's load peak and the floor. If not, the worker is ended
   and reaped and the grant released (`memory_short`).
7. Load each role the job needs (`loading_model`); a refused load fails the job and keeps the worker.

`call(attempt, fn)` runs `fn` on the runner's thread with the worker ready; `fn` reaches the worker only through
`WorkerEngine`. When the job is cancelled at any point, the lane stops waiting or ends the worker and raises
`EngineStoppedError`; a grant still `asking` is settled.

## Invariants

- The record is durable before the host first hears of its grant, and removed only on a validated `released`.
- No worker starts before a validated `admit` of a cold `reserve`; its barrier opens only on a validated bind
  `admit`.
- A started worker is ended and reaped, its whole process group, before any release; a worker that cannot be
  reaped keeps the grant recorded (`WorkerExitAmbiguousError`) and nothing new starts.
- An unclear reply never admits and never settles.
- After any wait or memory release the next ask comes 10 to 20 s later, drawn afresh each time, never growing.
- `status` is read only on the lane's turn, after a reserve has answered, never beside one.
- Nothing goes under `~/.local/state/voices/compute`.

## Who acts

One mutex, the turn, lets one thread act on the grant and the worker at a time:

- The runner's thread runs `ensure_worker` and `call`. Waiting for the turn or for the cadence ends as soon as
  the attempt is cancelled.
- A keeper thread, started on first need, acts when the turn is free: after `idle()` it ends a warm worker and
  settles the grant, and it releases an unsettled grant every 10 s until confirmed. A host that keeps answering
  `wait` never makes it give up.
- While the worker opens, loads or answers a call, a watcher thread polls the cancel every 0.1 s and reads memory
  every second, in real time. A cancel, a new OOM kill, pages swapped out or `MemAvailable` below the floor end
  the worker's process group at once. A cancelled job gets `EngineStoppedError`; memory pressure gets
  `LaneInterruption("memory_short")` and the stage runs again after the cadence. An answer that arrived before
  the stop stands. A worker that exits by itself fails the job with how it ended, unless memory shows the kernel
  ended it.
- `release_now()` wakes the keeper; it acts once the queue is idle.

`settle(stop)` is the service's start: it releases the recorded grant every 10 s until confirmed and returns
True, or False once `stop` is set. `close()` stops the keeper, ends the worker and tries one release; an
unconfirmed record stays for the next start.

## Cadences and bounds

| `LaneSettings` | Default | |
| --- | --- | --- |
| `ask_after` | 10 to 20 s | After any wait or memory release, uniform. |
| `bind_every`, `bind_within` | 2 s, 10 s | Binds answered `host_changing`. |
| `release_every` | 10 s | Releases not confirmed. |
| `open_within`, `load_within`, `call_within` | 120, 300, 600 s | Worker requests. |
| `stop_within` | 10 s | Ending a worker: SIGTERM, its grace, SIGKILL, the reap. |
| `watch_every`, `memory_every` | 0.1 s, 1 s | The watcher's polls. |

## Memory

Unified memory is read from the kernel, never reserved. The host keeps 16 GiB free at every moment.

| Need | Bytes |
| --- | --- |
| Importing Torch, once per worker | 0.33 GiB |
| Load peak `design`, `base`, `asr`, `align` | 7.83, 7.68, 8.60, 4.15 GiB |

A role's load peak is the drop in `MemAvailable` while it loads, which exceeds what it keeps afterwards plus what a
call adds. The figures are one run of the chosen engine on a Spark; the real engine's clone loader changes them and
loopback qualification measures them again. `MemoryProbe` raises `MemoryReadingError` when the kernel's files do
not read whole, and the job fails rather than run unguarded.

## The engine

`voices.spark.worker_engine.WorkerEngine(lane, catalogue=SPARK)` is the Spark's `Engine`. `model()` answers from the
catalogue without a worker; the Spark admits only its pinned revisions. Each other call, inside `lane.call`:

- makes a private `calls/<uuid>/` in the worker's root; `recognize` and `align` write `input.f32` (mono float32 at
  16 kHz) there, and `speak` puts the reference at `refs/ref-<sha256>.wav` once, whole or not at all;
- sends one request through the lane and refuses a refusal as `GenerationError`;
- reads `out.wav` without following a link and requires its SHA-256, layout, rate and length to match the reply
  and every sample to be finite;
- removes the call folder. `WorkerSetup.start()` clears `calls/`, `refs/` and `tmp/` before each worker.

A transcript becomes a one-segment draft; an empty one is a `GenerationError`. Alignment words are validated as
`AlignmentWord`. Japanese and Korean alignment are refused (`missing_dependency`): the Spark's engine has no
`nagisa` or `soynlp`. Results carry the worker's interpreter, executable, source hash and packages from `hello` and
`ready`, with `source_scope` `dgx-worker-source-at-execution`; its CUDA and device are not kept, because the record
has no key for them.

## Not built yet

These are planned and not in the lane today; nothing here reads a handover notice or a waiting studio.

- DGX handover notices: `_dispatch_closed()` is the one place that stops new dispatch (it returns False today and
  already stops bind retries, calls and requests), and the watch of the exchange under way (`Watch.halt`) is the
  one place that ends the worker now from another thread.
- Stepping aside for a waiting studio, the hold-off after it, and 0.25 s releases while a notice is live or a
  studio waits.
- The quiet period: today `idle()` lets the worker go at once.

## Tests

`tests/spark_lane_rig.py` builds one lane on the [test host](spark-slot.md#test-host), real worker children on the
fake engines, scripted memory and a clock moved only by the lane's own waits. Crash cases run a service in a child
(`tests/spark_lane_child.py`) that dies before or after one host call, then rebuild the lane on the same state
folder.

| Cases | File |
| --- | --- |
| 1 to 7: crashes, the old worker holding the lock, reboot | `test_spark_lane_crash.py` |
| 13 to 16: bind answers | `test_spark_lane_bind.py` |
| 17 to 20: lost and malformed replies | `test_spark_lane_replies.py` |
| 21 to 26: cadence, memory, release cadence, settle after stop, unsettled start | `test_spark_lane_cadence.py` |
| The ordinary life, the engine's calls, cancel and memory pressure mid-call | `test_spark_lane_flow.py` |
| Reading `/proc` and saying what pressure is | `test_spark_memory.py` |
