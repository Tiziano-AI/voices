# DGX Spark lane

On the DGX Spark, `voices.spark.custody.lane.CustodyLane` is the job runner's [lane](jobs.md#the-lane). It holds the
host's GPU slot for one worker at a time inside delegated cgroup2 subtrees under the unit's root cgroup `C`: it
records a grant, asks the host for the slot, starts the [worker](spark-worker.md) in `C/worker-<grant>` only once
admitted, binds that worker and opens its barrier only once the bind is admitted, loads the roles a job needs and runs
the job's calls on it. The custodian thread ends the worker, proves its cgroup empty, writes a durable release-pending
note and releases the grant; an idle worker stays warm for a quiet period, or gives the GPU back sooner on a handover
notice, memory pressure, cancel or a waiting sibling studio. [GPU slot](spark-slot.md) owns `gpu-slot`, `grant.json`,
`settle.json` and dead-instance settlement.

## What it is built from

| Part | Module | Responsibility |
| --- | --- | --- |
| `CustodyLane` | `voices.spark.custody.lane` | Implements `Lane`: owns `Custody`, `BringUp`, `Custodian`, `Sentinel`, `Observer` and `guarded()` slot runner. |
| `Custody` | `voices.spark.custody.custody` | Single source of truth for the held grant, phase, drain urgency, active exchange ticket, notice freshness and quiet timer; holds no I/O under its lock. |
| `BringUp` | `voices.spark.custody.bring_up` | Job-thread step machine from no grant to an open worker with needed roles loaded; owns worker pipes. |
| `Custodian` | `voices.spark.custody.custodian` | Sole thread that kills draining workers (`cgroup.kill`), checks the live proof, persists release-pending, releases/reconciles the grant, reaps the leader, removes `grant.json`, retires the empty cgroup and pings `WATCHDOG=1`. |
| `Sentinel` | `voices.spark.custody.sentinel` | Reads `~/.local/state/dgx/gpu-slot-handover.json` and kernel memory pressure every `1 s`; closes admission and latches `handover` or `memory` drains. |
| `Courtesy`, `Observer` | `voices.spark.custody.courtesy` | Step-aside status observer (`5 s`), hold-off (`35 s`, or `169 s` when another studio is waiting or post-restart) anchored to `settle.json`, and `10–20 s` ask cadence. |
| `Exchanges` | `voices.spark.custody.exchange` | Registers each open/load/call exchange against `Custody` and the attempt's cancel latch; maps worker endings to `LaneInterruption`, `EngineStoppedError` or `GenerationError`. |
| `Launch`, `WorkerPipe` | `voices.spark.custody.{launch,worker_pipe}` | Per-grant `C/worker-<grant>` cgroup creation, worker spawn, placement wait, `hello`/`open`/request framing, `cgroup.kill`, live proof (`Leader` exited and `cgroup.events` `populated 0`) and reap. |
| `GrantStore`, `settle` | `voices.spark.custody.{grant_store,settle,census,seam,systemd}` | `grant.json`, `settle.json` (`LastSettle`), kernel cgroup2 seam, unit authentication and dead-instance settlement. |
| `WorkerSetup`, `Memory` | `voices.spark.{lane_setup,memory,worker_engine}` | Worker paths, result `WorkerIdentity`, `/proc` memory probe and `WorkerEngine`. |

`CustodyLane` starts only after [service startup settlement](spark-service.md#start) has taken `model.lock`, proved
`C` empty and settled any prior grant.

## Phases and bring-up

Each held grant moves through `recording` -> `asking` -> `admitted` -> `bound` -> `open` -> `acknowledged`. Every slot
command runs under `Custody.mutex` after `Custody.may(grant, phase, leader)`.

1. **Wait out drains, faults and hold-off.** While a drain or `acknowledged` clean-up runs, or while the handover
   notice is unread/faulty/stale (`> 5 s`), admission is closed and jobs wait without recording a grant. After a
   release, `Courtesy` enforces hold-off anchored to `settle.json` on the monotonic boot-time clock across restarts
   (`35 s`, or `169 s` when a sibling studio is seen waiting) and `10–20 s` ask cadence after waits or memory drains.
2. **Record and reserve.** `MemTotal` must fit the job's roles plus the `16 GiB` host floor (`memory_insufficient`
   otherwise). `GrantStore.write` durably links `grant.json` (`voices-<uuid4>`) before `reserve`; a `RecordNotFlushed`
   failure latches a `failed` drain so that key is settled unused. `Wait` or `SlotUncertain` keeps the same grant for
   the next ask; `Refuse` fails the job (`slot_refused`) and drains the grant.
3. **Launch and bind.** `MemAvailable` must fit Torch + first role + `16 GiB` floor. `Launch` creates
   `C/worker-<grant>`, spawns `<engine python> -I -B -S main.py <engines> <procs-fd> <cgroup>` behind its barrier,
   waits for self-placement and `hello`, then calls `bind`. `Wait(host_changing)` retries every `2 s` within `10 s`
   while admission stays open; any other non-admit drains the grant (`Refuse` fails the job).
4. **Open and load.** After bind `Admit`, `open` runs the engines module and returns `WorkerIdentity`; each missing
   role checks `MemAvailable` and loads once per worker.

## Invariants

- **Delegated cgroup2 containment:** systemd starts `voices serve` in `C/service` (`Delegate=yes`,
  `DelegateSubgroup=service`); each worker places itself in `C/worker-<grant>` and sets `PR_SET_NO_NEW_PRIVS` before
  `hello`. `cgroup.kill` ends the leader and any `setsid`/double-forked descendants.
- **Proof before release:** `Custodian` releases only after `Launch.proved()` confirms the leader exited (or never
  started) and `C/worker-<grant>` reads `populated 0` and empty `cgroup.procs` on a verified cgroup2 mount.
- **No replayed releases:** `Custodian` persists `settle.json` with `pending=True` before sending `gpu-slot release`.
  After `SlotUncertain` (or after a crash before `released=True` is written), recovery reconciles read-only via
  `gpu-slot status` by grant ID and never sends another `release` unless the host proves the grant is still `held`.
- **Bounded slot calls and watchdog:** `guarded()` kills the service (`exit 70`) if a slot command cannot start or is
  not seen ending within `5 s` after its `5 s` timeout. `Custodian` pings `WATCHDOG=1` only after `READY=1`, after a
  completed pass, and while `Sentinel`'s last notice read is `<= 5 s` old; `WatchdogSec=30` catches any hung lane.
- **Drain urgencies:** `when_idle` (`release`, `180 s` quiet period) applies while the queue is idle; `after_exchange`
  (`step_aside`) finishes the current exchange; `now` (`handover`, `memory`, `cancel`, `failed`) ends the worker at
  once. `handover` overrides every other drain. Latching never kills on the job book's lock; `Custodian` ends the worker.
- **No legacy compute path:** nothing writes under `~/.local/state/voices/compute`.

## Cadences, memory and engine

| `Times` | Default | Meaning |
| --- | --- | --- |
| `kill_every` | `0.25 s` | Custodian `cgroup.kill` cadence while proving a draining worker gone. |
| `release_every`, `release_soon` | `10 s`, `0.25 s` | Unacknowledged release or cleanup retry; `release_soon` for `handover`/`step_aside`. |
| `notice_every`, `notice_stale` | `1 s`, `5 s` | Sentinel notice/memory cadence and freshness ceiling for admission and watchdog pings. |
| `status_every`, `quiet` | `5 s`, `180 s` | Observer `status` cadence and idle worker warm retention. |
| `bind_every`, `bind_within` | `2 s`, `10 s` | Bind retry cadence and window on `host_changing`. |
| `hello_within`, `open_within`, `load_within`, `call_within` | `10`, `120`, `300`, `600 s` | Worker exchange timeouts. |

Unified memory is read from `/proc` (never reserved) with a `16 GiB` host floor (`0.33 GiB` Torch import; load peaks
`7.83`, `7.68`, `8.60`, `4.15 GiB` for `design`, `base`, `asr`, `align`). Unreadable `/proc` fails with
`MemoryReadingError`.

`voices.spark.worker_engine.WorkerEngine(lane, catalogue=SPARK)` runs each call under `lane.call` in a private
`calls/<uuid>/` folder, deduplicating Base references in `refs/ref-<sha256>.wav`, validating `out.wav` without
following symlinks (hash, layout, rate, length, finite samples), refusing Japanese/Korean alignment upfront
(`missing_dependency`), and recording `WorkerIdentity` (`source_scope="dgx-worker-source-at-execution"`, engine folder,
CUDA device and call `facts` in `compute`).

## Tests

`tests/custody_lane_rig.py` and `tests/custody_tree.py` drive `CustodyLane` over a synthetic cgroup2 tree and
[FakeSlotHost](spark-slot.md#test-host) with real worker children (`tests/custody_worker.py`).

| Proves | File |
| --- | --- |
| cgroup2 seam, mountinfo verification, census proof and `systemd` unit witnesses | `test_custody_seam.py`, `test_custody_census.py`, `test_custody_systemd.py` |
| Grant record and `settle.json` (including `pending` round-trip and escape bounds) | `test_custody_grant_store.py` |
| Dead-instance settlement (`--after-stop`, at start, operator) and release-pending reconciliation | `test_custody_settle.py`, `test_custody_settle_pending.py` |
| Worker confinement, launch/cgroup proof, pipe framing and hostile frames | `test_custody_confine.py`, `test_custody_launch.py`, `test_worker_pipe.py`, `test_worker_hostile_frames.py` |
| Custody state machine, courtesy/hold-off, sentinel, custodian/watchdog and full lane integration | `test_custody_state.py`, `test_custody_courtesy.py`, `test_custody_sentinel.py`, `test_custody_custodian.py`, `test_custody_lane.py`, `test_lane_real_cli.py` |
| `/proc` memory readings and pressure detection | `test_spark_memory.py` |
