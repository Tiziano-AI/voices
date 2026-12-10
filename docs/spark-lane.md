# DGX Spark lane

On the DGX Spark, `voices.spark.lane.SlotLane` is the job runner's [lane](jobs.md#the-lane). It holds the host's
GPU slot for one worker at a time: it records a grant, asks the host for the slot with it, starts the
[worker](spark-worker.md) only once admitted, binds that worker and opens its barrier only once the bind is
admitted, loads the roles a job needs and runs the job's calls on it. It keeps an idle worker for a quiet period,
then ends it, reaps it and releases the grant until the host confirms; it gives the GPU back sooner when the DGX
host reclaims it with a handover notice or another studio waits for it. The [GPU slot](spark-slot.md) page owns
the host's command, its replies, the grant record and its settle.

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
| `NoticeFile` | `voices.spark.handover` | The host's handover notice, `~/.local/state/dgx/gpu-slot-handover.json` by default, dated by `time.time`: `read()` gives a `Notice`, a `NoticeFault` or None. |

`SlotLane(cli, grants, setup, memory, *, clock=None, settings=None, jitter=random.uniform, notices=None)` reads the
record at once: a grant found there belongs to an earlier service, so the lane starts in `settling`. `SlotLane`
holds the job's side; its base `LaneHold` (`voices.spark.lane_hold`) keeps the grant and gives it back.

## Phases

| `phase` | Meaning |
| --- | --- |
| `idle` | No grant recorded, no worker. |
| `asking` | A grant recorded and asked for, not admitted yet; kept across the host's waits and unclear answers. |
| `bound` | A worker bound to the grant, its barrier open, some roles loaded. |
| `settling` | A grant to give back: any worker is ended and reaped first, then `release` until `released`. |

The steps of one `ensure_worker(attempt)`, each one only after the one before:

1. While `settling`: end any worker not yet reaped, then release once; unless confirmed, the release goes again
   10 s later, or 0.25 s later while a handover notice is live (the first within `notice_every` of the notice)
   or a step aside is under way. The job shows the
   handover (`dgx_handover`), the step aside (`stepping_aside`) or the host's words (`grant_unsettled`). No grant
   is recorded and no worker starts meanwhile.
   While the handover notice cannot be validated, the job shows `dgx_handover` with the fault, and nothing is
   asked, started, opened or loaded until it can; a worker is kept.
   After stepping aside, no `reserve` goes until a `status` (one at once, then every 5 s) shows that studio
   holding the GPU, or for 35 s; the job shows `stepping_aside`.
2. Before a new grant: the job's roles must fit in `MemTotal`, or the job fails (`memory_insufficient`) with
   nothing recorded or sent.
3. Record the grant (`voices-<uuid4>`) durably, then `reserve` with it.
   - `wait`: the job shows the host's reason (`slot_wait`; after `gpu_in_use` one `status` names the studio
     holding the GPU, if it is one) and the same grant is asked again 10 to 20 s later.
   - An unclear answer (`SlotUncertain`): no worker; the same grant is asked again 10 to 20 s later. The host
     treats a repeat of the same grant from the same service as the same request.
   - `refuse`: the job fails (`slot_refused`) and the grant is settled.
4. Admitted: a live notice for the grant releases it with no worker started. `MemAvailable` must hold Torch, the
   first role's load peak and the host's floor. If not, the grant is released with no worker started
   (`memory_short`), which counts as a wait for the cadence.
5. Start the worker behind its barrier (`loading_model`), then bind it.
   - `admit`: open the barrier; the worker's `ready` gives the results' runtime identity.
   - `wait` `host_changing` with no live notice for the grant (and none that cannot be read): the bind goes again
     every 2 s while the next would go within 10 s of the first (6 binds at most), the worker still behind its
     barrier; a notice read meanwhile that closes dispatch sends no other bind.
   - Any other answer, or the last `host_changing`: the worker is ended and reaped behind its barrier, then the
     grant is released; a `refuse` fails the job, anything else waits 10 to 20 s and asks with a new grant.
6. Before each load, `MemAvailable` must hold that role's load peak and the floor. If not, the worker is ended
   and reaped and the grant released (`memory_short`).
7. Load each role the job needs (`loading_model`); a refused load fails the job and keeps the worker. After each
   load the lane reads `status` (see [stepping aside](#stepping-aside)).

`call(attempt, fn)` runs `fn` on the runner's thread with the worker ready; `fn` reaches the worker only through
`WorkerEngine`. When the job is cancelled at any point, the lane stops waiting or ends the worker and raises
`EngineStoppedError`; a grant still `asking` is settled. Each exchange with the worker (an open, a load, a request)
first asks the attempt's [latch](jobs.md#the-lane) and is not sent once the job is cancelled. `stop()` latches the
attempt in hand the same way: nothing more is sent, and the stage goes back to the queue (`service_restarted`)
without its job being cancelled.

## Invariants

- The record is durable before the host first hears of its grant, and removed only on a validated `released`.
- No worker starts before a validated `admit` of a cold `reserve`; its barrier opens only on a validated bind
  `admit`.
- A started worker is ended and reaped, its whole process group, before any release; a worker that cannot be
  reaped keeps the grant recorded (`WorkerExitAmbiguousError`) and nothing new starts until a stop reaps it. That
  holds from its hello on: when `spawn` raises it, the lane keeps the error's `stop`.
- What an exchange established (the bind, the roles loaded, the runtime identity) belongs to the worker that
  answered: a new worker starts with none, and an open or load answered just as its worker is stopped counts for
  nothing.
- No wait on the turn goes longer than `notice_every` without reading the notice; a read that closes dispatch
  ends it.
- A job whose wait cannot be shown (`attempt.wait` raises) leaves the lane as it can go on from: a grant asked for
  is settled, a worker not yet open is reaped before the release, an open one stays.
- An unclear reply never admits and never settles.
- After any wait or memory release the next ask comes 10 to 20 s later, drawn afresh each time, never growing.
- `status` is read only on the lane's turn, never beside a reserve: after a `gpu_in_use` wait, after each load and
  request, while the worker idles and while an ask is held off. No two `gpu-slot` calls overlap.
- Each exchange with the worker passes the dispatch gate (`DispatchGate`): it registers before a drain begins and
  the drain ends it, or it sees the drain and is never sent. None is sent after its job's cancel returned.
- Nothing goes under `~/.local/state/voices/compute`.

## Who acts

One mutex, the turn, lets one thread act on the grant and the worker at a time:

- The runner's thread runs `ensure_worker` and `call`. Waiting for the turn or for the cadence ends as soon as
  the attempt is cancelled.
- A keeper thread, started on first need, acts when the turn is free: after `idle()` it keeps the worker for the
  quiet period, reading `status` every 5 s, then ends it and settles the grant; it releases an unsettled grant
  until confirmed. A host that keeps answering `wait` never makes it give up.
- A watchdog thread reads the handover notice every second from the first `ensure_worker` or `settle` until
  `close()`; it ends a reclaimed worker itself, at once, turn or no turn.
- While the worker opens, loads or answers a call, a watcher thread polls the cancel every 0.1 s and reads memory
  every second, in real time. A cancel, a new OOM kill, pages swapped out or `MemAvailable` below the floor end
  the worker's process group at once. A cancelled job gets `EngineStoppedError`; memory pressure gets
  `LaneInterruption("memory_short")` and the stage runs again after the cadence. A call's answer that arrived
  before the stop stands, and a memory stop still delays the next ask; an open or load does not, and the next
  attempt starts a new worker. A worker that exits by itself fails the job with how it ended, unless memory shows
  the kernel ended it or it ended on a SIGTERM from outside Voices (a systemd stop of the control group): then the
  job is requeued `service_restarted`.
- `release_now()` lets an idle worker go at once, and a busy one once the queue is empty (`idle()`).

`settle(stop, report)` is the [service's start](spark-service.md#start): it releases the recorded grant every 10 s
until confirmed (every 0.25 s once a notice for it is live, the first within `notice_every`), passing the host's
words to `report` after each try, and returns True, or False once `stop` is set. `stop()`, from the runner's close,
ends the attempt in hand with `LaneInterruption("service_restarted")` and refuses every later one the same way.
`close()` stops the keeper and the watchdog, ends the worker and tries one release; an unconfirmed record stays for
the next start.

## Cadences and bounds

| `LaneSettings` | Default | |
| --- | --- | --- |
| `ask_after` | 10 to 20 s | After any wait or memory release, uniform. |
| `bind_every`, `bind_within` | 2 s, 10 s | Binds answered `host_changing`. |
| `release_every`, `release_soon` | 10 s, 0.25 s | Releases not confirmed; the second while a notice is live or for 35 s after stepping aside began. |
| `quiet` | 180 s | An idle worker is kept this long after its last exchange. |
| `status_every`, `hold_off` | 5 s, 35 s | Status reads while the worker idles or an ask is held off; the longest hold-off. |
| `notice_every` | 1 s | The watchdog's reads of the handover notice; the longest wait on the turn between reads. |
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
`AlignmentWord`. Japanese and Korean alignment are refused (`missing_dependency`) by `require_alignment`, which
the job's submit asks before any worker or model and `align` asks again: the Spark's engine has no `nagisa` or
`soynlp`. `lane.identity` is the open worker's `WorkerIdentity` from `hello` and `ready`; each result's runtime
is the worker's interpreter, executable, source hash and packages, with `source_scope`
`dgx-worker-source-at-execution`, and a `compute` in the shape the legacy DGX lane fills: `backend` `dgx`, the
call's id as `invocation`, the checkpoint and its revision, the engine environment's folder as `image`, Torch's
CUDA version (`cuda_compiled`) and the GPU's name as `cuda`, and the call's facts as `controls`.

## Giving the GPU back

**Quiet period.** An idle worker is kept for `quiet` (180 s, about what giving the slot back and retaking it costs
the host) after its last exchange; a job that comes meanwhile uses it warm. Then the worker is ended and the grant
released. `release_now()` shortens that to now.

**Handover notice.** The host writes it naming a grant, then waits 30 s for the GPU. The lane reads it every second
and before each step and exchange, as the host does: a regular file of this user, private, with one link, at most
64 KiB, holding exactly `grant`, `requested_by`, `requested_at` and `reason` of the host's types.

- A notice for the lane's grant at most 30 s old by the host's clock (one dated ahead counts as new): nothing new
  is dispatched; the worker's process group is ended at once, reaped by one monotonic deadline, 30 s less the
  notice's age less 3 s (SIGKILL after the 2 s grace, or at once when less is left); then the grant is released
  every 0.25 s until `released`. A request under way raises `LaneInterruption("dgx_handover")`, or
  `EngineStoppedError` when its job was cancelled; its output was never written, so the stage runs again.
- A notice that cannot be validated: nothing new is dispatched and nothing is ended; the request under way
  finishes, the next is requeued, and the job shows the fault (`dgx_handover`) until the notice is fixed or gone.
- A notice for another grant, or older than 30 s: nothing changes.

### Stepping aside

While a worker is bound the lane reads `gpu-slot status --owner voices` after each load and request, and every 5 s
while the worker idles; it never reads the host's waiters file. When `waiting_owners` names another studio behind
the lane's own grant, an idle worker goes at once and a busy one after the request under way: a later request of
the same call is requeued `stepping_aside`, naming that studio. After that release no ask goes until a `status`
shows that studio holding the GPU, or 35 s pass. A quiet-period, `release_now`, memory or handover release holds
no ask off. A four-key status (a host before revision 3), `unresolved`, an error or a lost reply changes nothing.
A handover overrides a step aside under way, never the reverse.

## Tests

`tests/spark_lane_rig.py` builds one lane on the [test host](spark-slot.md#test-host) and its notice, real worker
children on the fake engines, scripted memory and a clock moved only by the lane's own waits (a test can make one
thread's waits real). Its lanes have no quiet period unless a test sets one. Crash cases run a service in a child
(`tests/spark_lane_child.py`) that dies before or after one host call, then start the
[service](spark-service.md#tests) on the same state folder.

| Cases | File |
| --- | --- |
| 1 to 7: crashes, the old worker holding the lock, reboot; each next service settles, then serves | `test_spark_lane_crash.py` |
| 8 to 12: handover idle, loading, calling (a batch keeps its published row), just after the bind; notices that cannot be validated or are not for the grant | `test_spark_lane_handover.py` |
| 13 to 16: bind answers | `test_spark_lane_bind.py` |
| 17 to 20: lost and malformed replies | `test_spark_lane_replies.py` |
| 21 to 26: cadence, memory, release cadence, settle after stop, unsettled start | `test_spark_lane_cadence.py` |
| 27 to 33: stepping aside idle and busy, the hold-off's end and expiry, none after an ordinary release, no overlapping calls, statuses that say nothing; the quiet period and `release_now` | `test_spark_lane_step_aside.py` |
| A worker that cannot be reaped as it starts; an open, load or call answered as its worker is stopped | `test_spark_lane_races.py` |
| A notice while the lane waits to release, ask or bind; a wait that cannot be shown, at each point it is shown | `test_spark_lane_waits.py` |
| 34 to 37: an older host, the private state root, the command and the worker as the service's child, old processes never signalled | `test_spark_service_host.py` |
| A stop while waiting for the GPU; one full cycle through the test host's script run as a real child | `test_spark_lane_flow.py`, `test_lane_real_cli.py` |
| Reading the notice and the status, the dispatch gate | `test_spark_handover.py` |
| The ordinary life, the engine's calls, cancel and memory pressure mid-call | `test_spark_lane_flow.py` |
| Reading `/proc` and saying what pressure is | `test_spark_memory.py` |
