# DGX Spark service

On a DGX Spark the Studio, its job queue and the GPU lane run as one long-lived process, `voices serve`, which this
user's systemd manager runs as `voices.service`. The Mac has no service: there `voices ui` runs the Studio, and the
service commands refuse, naming `voices ui`. On a Spark `voices ui` refuses, naming `voices service start`, and a
Studio that loses its service says to run that command. The [lane](spark-lane.md) owns the grant and the worker; the
[jobs](jobs.md) own the queue.

## What it is built from

| Part | Module | Contract |
| --- | --- | --- |
| Places | `voices.spark.places` | `SparkPlaces.default()`: every path below. `check(places)` reads what the service needs; `Readiness.refusals()` says in words what is missing. |
| Service | `voices.spark.service` | `run_service(places, parts, stop) -> int` starts in order and serves until `stop` is set; `serve()` runs it with everything real until SIGTERM or SIGINT. |
| Status | `voices.spark.service_status` | Stages, the status line, and `read_status(places, unit)`: one reading of systemd, the listener, the grant record and lingering. |
| Unit | `voices.spark.unit` | `unit_text(voices)`: the unit file, each directive with its reason as a comment. |
| systemd | `voices.spark.systemctl` | `UserUnit(run)`: `show()` and `act(...)` through `systemctl --user`; tests inject `run`. |
| Client | `voices.spark.client` | `ServiceClient(port)` and `probe(port)`: requests to the listener, never a model. |
| Commands | `voices.cli_service` | `serve`, `service ...` and `release`. |
| Doctor | `voices.spark.doctor` | The Spark's doctor sections. |

Nothing here imports Torch or MLX, and nothing but the service's lane runs DGX's `gpu-slot`.

## Places

| What | Where |
| --- | --- |
| Library | `~/.voices`, or `VOICES_LIBRARY` |
| Outputs | `~/.local/share/voices/outputs` |
| State | `~/.local/state/voices/spark/`: `model.lock`, `grant.json`, `jobs/`, `worker/`; the root is exactly 0700 and holds nothing else of Voices |
| Speech engine | `~/.local/share/voices/engines/f-5151/bin/python`, Voices' own environment for the worker |
| Checkpoints | DGX's `~/.local/share/dgx/models/hub`, read by path and offline: `models--<org>--<name>/snapshots/<revision>/` with its `config.json` |
| GPU host | DGX's `serve.py`, run as `/usr/bin/python3 -B serve.py gpu-slot ...` with no shell; its handover notice |
| Listener | `127.0.0.1:8765` |

## Start

`voices serve` acts in this order and listens only at the end:

1. Prepare the private state folder. A root or `spark/` that is a link, not a directory, not this user's or not mode
   exactly 0700 is refused and never repaired.
2. Take the service lock. The worker inherits it, so while an earlier service or a worker it left still runs the
   service says `waiting` and tries every second, never signalling anyone.
3. Settle a recorded grant before anything else: say `settling`, then release it every 10 s (every 0.25 s once a
   notice for it is live) until the host answers `released`. After each try the status text carries the host's
   words. A `wait` is retried in process, never turned into an exit; the grant is never adopted.
4. Say `starting`, check the machine, finish the library's and the outputs' interrupted publications, then build the
   Studio, whose job store recovers its jobs.
5. Say `serving` and listen with the Studio and the job API, the runner on the lane, and the lane's watchdog and
   quiet period.

The machine is checked after settling, so a grant an earlier service left goes back even when something the service
needs has gone since; settling needs only DGX's `serve.py`.

## Stop

SIGTERM or SIGINT stops the runner first: the lane ends the attempt in hand with
`LaneInterruption("service_restarted")`, so its job goes back to the queue and runs again at the next start, and the
lane takes no new one. Open requests then get 3 s; the lane ends the worker and tries one release; the service says
`stopping` and exits 0. A stop while it waits for the lock or settles also exits 0. systemd's `ExecStopPost` then
settles what is left (see [the unit](#the-unit)).

A worker ended by SIGTERM from outside Voices, as systemd does when it stops the control group, puts its job back
too (`service_restarted`), instead of failing it as a worker that exits by itself.

## Exit statuses

| Status | When | systemd |
| --- | --- | --- |
| 0 | Stopped | Done |
| 78 | Refused: what a restart cannot cure. An unsafe state folder; a grant record that cannot be read; FFmpeg not on `PATH`; no engine interpreter; a worker file or the Studio's pages missing from this install; a pinned snapshot missing from the hub; an interrupted publication that cannot be finished | Not restarted (`RestartPreventExitStatus`) |
| 1 | The listener ended by itself | Restarted |
| 5 | The port is taken (`service_control`) | Restarted |
| other | Anything else | Restarted |

A refusal says `refused` with its words, which the command then prints as error `service_refused`.

## Status

The service says each stage to the journal (stderr) and to systemd as its status text, `<stage>: <words>`, where the
stage is `waiting`, `settling`, `starting`, `serving`, `stopping` or `refused`. It takes `NOTIFY_SOCKET` out of its
environment first, so the worker never inherits it.

`voices service status` reads, once each and changing nothing: `systemctl --user show voices.service`, a GET to
`/api/service` on the listener, the grant record (without the lock) and `/var/lib/systemd/linger`. It runs no
`gpu-slot` command. Its `state` is one of:

| State | Meaning |
| --- | --- |
| `not_installed` | No unit file and systemd knows none |
| `waiting`, `settling`, `serving`, `stopping` | Active, at that stage |
| `starting` | Being started, or active and checking before it listens |
| `restarting` | Waiting to be restarted after a failure |
| `failed` | Ended in failure; 78 is a refusal |
| `stopped` | Not running |
| `unknown` | systemd could not be asked and the listener does not answer (`serving` if it does) |

## The unit

`voices service install` writes `$XDG_CONFIG_HOME/systemd/user/voices.service` (`~/.config` by default), naming
the `voices` command beside the running interpreter; a path that would need quoting is refused. Each directive's
reason is a comment above it.

| Directive | Value | Why |
| --- | --- | --- |
| `Restart` | `on-failure` | A crash while holding the GPU would leave the host's shared LLM and embedder down until a person acts. |
| `RestartSec`, `StartLimitIntervalSec`, `StartLimitBurst` | `3`, `60`, `3` | The host design's values; `service start` resets a failed unit first. |
| `RestartPreventExitStatus` | `78` | Only the status Voices keeps for refusals no restart can cure. |
| `TimeoutStopSec` | `30` | An explicit, short stop. |
| `KillMode` | `control-group` | When the service ends, systemd ends the worker too; a closed pipe is not proof that it exited. |
| `ExecStopPost` | `-voices service settle --within 25` | Once the control group is gone, settle the grant; this covers an operator stop and an exhausted start limit. It has its own 30 s stop timeout (systemd 255), so 25 s leaves a margin; its failure does not fail the unit. |
| `Environment` | `HF_HUB_OFFLINE=1` | An offline start: the service downloads nothing. |
| `Type` | `exec` | Started once `voices serve` runs; the status text says whether it settles, checks or serves. |
| `NotifyAccess` | `main` | Lets the service, and only it, set that status text. |
| `OOMPolicy` | `continue` | When the kernel ends the worker for memory, the service carries on and the job runs again. |
| `WantedBy` | `default.target` | Starts with the user's manager: at boot once lingering is on. Voices does not turn lingering on; status reports it. |

`tests/test_unit_text.py` holds the exact text.

## Commands

All refuse on a Mac with `wrong_home` (exit 2). With `--json` each writes one document; the human form prints the
same in lines.

### `serve`

```bash
voices serve
```

Runs the service in this process, as the unit does. `voices --json serve` refuses (`invalid_input`): JSON mode
reads the service through `service status`.

### `service install`, `start`, `stop`, `status`, `uninstall`

```bash
voices service install
voices service start
voices --json service status
voices service stop
voices service uninstall
```

- `install` writes the unit, reloads systemd and enables it: `{"unit_file", "exec_start", "status"}`.
- `start` resets a failed unit, starts it and watches up to 10 s until it is waiting, settling or serving:
  `{"status"}`. A unit that fails or stops meanwhile is `service_control` (exit 5) naming why.
- `stop` stops it, the worker with it: `{"status"}`.
- `status` writes the status document itself: `unit`, `state`, `says` (the service's last words), `unit_file`,
  `systemd` (`load`, `active`, `sub`, `enabled`, `main_pid`, `result`, `exit_status`, `restarts`),
  `systemd_problem`, `listener` (`url`, `answering`, `version`, `problem`), `grant` (`recorded`, `grant`,
  `recorded_at`, `service_pid`, `problem`) and `linger`.
- `uninstall` stops the unit and, unless a grant is still recorded (`grant_unsettled`, exit 5), disables it, clears
  a failed state, removes the file and reloads systemd: `{"removed", "unit_file", "status"}`.

`start`, `stop` and `status` on a unit never installed say so and name `service install`.

### `service settle`

```bash
voices service settle
voices --json service settle --within 25
```

Gives back a grant a stopped service left: `{"outcome": "released" | "nothing_recorded", "grant"}`. While the
service or a worker it left holds the lock it refuses (`service_running`, exit 2): the service settles its own
grant. Otherwise it releases every quarter second until the host answers `released` or `--within` seconds pass (25
by default); a grant still unconfirmed stays recorded for the next start (`grant_unsettled`, exit 5, with the host's
words). With no state folder it creates nothing.

### `release`

```bash
voices release
voices --json release
```

Asks the running service to let the GPU go: an idle worker now, a busy one once the queue is empty. It writes
`{"asked": true, "service": ...}`, the service's own `/api/service` answer. No service answering is
`service_not_running` (exit 3), naming `voices service start`; a Mac's Studio answering there is refused.

## Doctor

On a Spark, `voices --json doctor` reports `home: "spark"`, the library and runtime as on a Mac, then `outputs`,
`studio_bundle`, `ffmpeg`, `models` (the hub and each pinned checkpoint's `model_id`, `revision`, `snapshot` and
whether it is `present`), `engine` (its interpreter and the worker's files), `service` (the status document above)
and `refusals`, the words `voices serve` would refuse with now. It asks the GPU host nothing, starts no worker and
imports no Torch. A Mac's doctor reports `home: "mac"`.

## Tests

The service runs in-process on the [test host](spark-slot.md#test-host) with real worker children on the fake
engines, a temporary home and an injected listener; `systemctl` never runs.

| Proves | File |
| --- | --- |
| The unit's exact text and each designed directive | `test_unit_text.py` |
| Start order, settle before listen, each refusal's 78, stop, the listener, the status socket | `test_spark_service.py` |
| Lane cases 1 to 7 through the service | `test_spark_lane_crash.py` |
| Lane cases 34 to 37: an older host, the private state root, the command and the worker as the service's child, old processes never signalled | `test_spark_service_host.py` |
| The commands on both homes, with systemd and the listener stood in | `test_cli_service.py` |
| `serve` and doctor in a child without Torch or the Mac's packages | `test_spark_imports.py` |
