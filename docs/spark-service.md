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
| Service | `voices.spark.service` | `run_service(places, parts, stop, public_origin=None) -> int` starts in order and serves until `stop` is set; `serve(public_origin)` runs it with everything real until SIGTERM or SIGINT. |
| Status | `voices.spark.service_status` | Stages, the status line, and `read_status(places, unit)`: one reading of systemd, the listener, the grant record and lingering. |
| Unit | `voices.spark.unit` | `unit_text(voices, public_origin=None)`: the unit file, each directive with its reason as a comment; `named_origin(text)` reads back the public origin a unit names. |
| systemd | `voices.spark.systemctl` | `UserUnit(run)`: `show()` and `act(...)` through `systemctl --user`; tests inject `run`. |
| Client | `voices.spark.client` | `ServiceClient(port)` and `probe(port)`: requests to the listener, never a model. Every library, outputs and engine command is its client here; [Spark CLI](spark-cli.md) owns that. |
| Commands | `voices.cli_service` | `serve`, `service ...` and `release`. |
| Doctor | `voices.spark.doctor` | The Spark's doctor sections. |

Nothing here imports Torch or MLX, and nothing but the service's lane runs DGX's `gpu-slot`.

## Places

| What | Where |
| --- | --- |
| Library | `~/.voices`, or `VOICES_LIBRARY` |
| Outputs | `~/.local/share/voices/outputs` |
| State | `~/.local/state/voices/spark/`: `model.lock`, `grant.json`, `jobs/`, `worker/`; the root is exactly 0700 and holds nothing else of Voices |
| Speech engine | `~/.local/share/voices/engines/f-5151-d72545d4dfa8/bin/python`, Voices' own locked environment for the worker, which `voices engine install` builds ([engine](spark-engine.md)) |
| Checkpoints | DGX's `~/.local/share/dgx/models/hub`, read by path and offline: `models--<org>--<name>/snapshots/<revision>/` holding whole every file the hub records for that revision; `voices model fetch --download` completes one that is not ([how](spark-engine.md#voices-model-fetch---download)) |
| GPU host | DGX's `serve.py`, run as `/usr/bin/python3 -B serve.py gpu-slot ...` with no shell; its handover notice |
| Listener | `127.0.0.1:8765`, whatever [public origin](#public-origin) it admits |

## Start

`voices serve` acts in this order and listens only at the end:

1. Prepare the private state folder. A root or `spark/` that is a link, not a directory, not this user's or not mode
   exactly 0700 is refused and never repaired.
2. Take the service lock, which must be a regular file of this user's. The worker inherits it, so while an earlier
   service or a worker it left still runs the service says `waiting` and tries every second, never signalling
   anyone.
3. Settle a recorded grant before anything else: say `settling`, then release it every 10 s (every 0.25 s once a
   notice for it is live) until the host answers `released`. After each try the status text carries the host's
   words. A `wait` is retried in process, never turned into an exit; the grant is never adopted.
4. Say `starting`, check the machine, then build the Studio, whose runner finishes or undoes the library's and the
   outputs' interrupted publications and recovers its jobs; one it must leave is shown in `queue.problems`, never a
   refusal ([publication](publication.md#start)).
5. Listen with the Studio and the job API, the runner on the lane, and the lane's watchdog and quiet period; say
   `serving` only once the bound socket accepts, so a command that follows finds the Studio.

A stop that arrives once the Studio is built, or a listener that cannot bind, still closes what building it opened:
the upload spool and the runner, whether or not the app's lifespan ran.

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
| 0 | Stopped, also while it waits for the lock or settles | Done |
| 78 | Refused: what a restart cannot cure. `voices serve` on a machine that is not a DGX Spark (`wrong_home`, `unsupported_home`); a state root, `spark/` or service lock that is a link, of another user, not a directory (the lock: not a regular file) or a folder not mode 0700; a state path or grant record this user has no permission for; a grant record that is a link or not a grant; a refused public origin; FFmpeg not on `PATH`; no installed speech engine matching its lock; a worker file or the Studio's pages missing from this install; a pinned snapshot not whole in the hub | Not restarted (`RestartPreventExitStatus`) |
| 75 | Cannot start for now (`spark_state_unavailable`): any other error of the system while it makes or opens the state folders, opens or locks the service lock, or reads the grant record, such as a full disk, an I/O error or no lock to be had. It says `stopping` with the cause; a recorded grant stays | Restarted |
| 1 | The listener ended by itself | Restarted |
| 5 | The port is taken (`service_control`): it says `stopping` with the port and that another program holds it | Restarted |
| other | Anything else | Restarted |

Whether a state, lock or record error is lasting is read from its `errno`: `ELOOP`, `ENOTDIR`, `EISDIR`, `EEXIST`,
`EACCES` and `EPERM` are about the path, so 78; any other is 75. A refusal says `refused` with its words, which the
command then prints as error `service_refused`.

## Status

The service says each stage to the journal (stderr) and to systemd as its status text, `<stage>: <words>`, where the
stage is `waiting`, `settling`, `starting`, `serving`, `stopping` or `refused`. It takes `NOTIFY_SOCKET` out of its
environment first, so the worker never inherits it.

`voices service status` reads, once each and changing nothing: `systemctl --user show voices.service`, a GET to
`/api/service` on the listener, the unit file's public origin, the grant record (without the lock) and
`/var/lib/systemd/linger`. It runs no
`gpu-slot` command. Its `state` is one of:

| State | Meaning |
| --- | --- |
| `not_installed` | No unit file and systemd knows none |
| `serving` | Active and the listener answers |
| `waiting`, `settling`, `stopping` | Active, at that stage |
| `starting` | Being started, or active and not answering yet: checking, recovering or binding |
| `not_answering` | Active and saying `serving`, but the listener does not answer: the journal says why; stop and start it |
| `restarting` | Waiting to be restarted after a failure |
| `failed` | Ended in failure; 78 is a refusal |
| `stopped` | Not running |
| `unknown` | systemd could not be asked and the listener does not answer (`serving` if it does) |

## The unit

`voices service install` writes `$XDG_CONFIG_HOME/systemd/user/voices.service` (`~/.config` by default), naming
the `voices` command beside the running interpreter; a path that would need quoting is refused. It writes a new
temporary file of a random name in that folder, created exclusively and without following links, flushes it to disk,
then renames it over the unit. Anything at the unit's name but this user's regular file (a link, a folder, another
user's file), or anything at the temporary's name, is refused and left as it is. Each directive's reason is a
comment above it.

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

`tests/test_unit_text.py` holds the exact text, with a public origin and without.

## Public origin

`voices service install --public-origin https://studio.example.com` makes the Studio also admit that one origin,
whose tunnel on this machine forwards its hostname to the listener, which stays on `127.0.0.1`. The unit's
`ExecStart` then runs `voices serve --public-origin <origin>`, with the origin's reason as a comment above it.

The value is one exact `https://` origin: lowercase DNS labels and an optional port other than 443, with no path,
query, fragment, credentials, wildcard, space or control character, and not localhost. The one parser
(`voices.edge.local_admission.parse_public_origin`) decides it, and the unit accepts only what it then writes as one
word systemd reads literally: no `%` specifier, `$` variable, quote, backslash or `;`. A value it refuses, or a second
`--public-origin`, is `invalid_input` (exit 2) and leaves the unit as it was; `voices serve` refuses such a value
with 78, as a restart would read the same unit.

Installing again without the option removes the origin and says so. The running service keeps what it started with
until `voices service stop` and `voices service start`. `service status` and doctor name both:
`public_origin.admitted`, what the answering Studio admits (its `/api/service` view's `public_origin`), and
`public_origin.unit`, what the unit names.

## Commands

All refuse on a Mac with `wrong_home` (exit 2; `serve` exits 78, which systemd does not restart). With `--json` each
writes one document; the human form prints the same in lines.

### `serve`

```bash
voices serve [--public-origin https://studio.example.com]
```

Runs the service in this process, as the unit does. `voices --json serve` refuses (`invalid_input`): JSON mode
reads the service through `service status`.

### `service install`, `start`, `stop`, `status`, `uninstall`

```bash
voices service install [--public-origin https://studio.example.com]
voices service start
voices --json service status
voices service stop
voices service uninstall
```

- `install` writes the unit, reloads systemd and enables it:
  `{"unit_file", "exec_start", "public_origin", "previous_public_origin", "status"}`.
- `start` resets a failed unit, starts it and watches up to 10 s for its Studio to answer, so the next command finds
  it: `{"status"}`, `serving`. A unit that fails, stops or is restarted meanwhile (a port another program holds) is
  `service_control` (exit 5) with its words. So is a Studio that has not answered by then, naming what the service
  does meanwhile (settling, waiting, starting, or running but not answering); it carries on, and `service status`
  says when it serves.
- `stop` stops it, the worker with it: `{"status"}`.
- `status` writes the status document itself: `unit`, `state`, `says` (the service's last words), `unit_file`,
  `public_origin` (`admitted`, `unit`), `systemd` (`load`, `active`, `sub`, `enabled`, `main_pid`, `result`, `exit_status`, `restarts`),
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
`studio_bundle`, `ffmpeg`, `models` (the hub and each pinned checkpoint's `model_id`, `revision`, `snapshot`,
whether it is `present`, its `state` and its `missing_files`, as `voices model fetch` reports them), `engine` (its
state against its lock, its packages and problems, and the worker's files; [engine](spark-engine.md)), `service`
(the status document above) and `refusals`, the words `voices serve` would refuse with now. It asks the GPU host
nothing, starts no worker and imports no Torch. A Mac's doctor reports `home: "mac"`.

## Tests

The service runs in-process on the [test host](spark-slot.md#test-host) with real worker children on the fake
engines, a temporary home and an injected listener, or the real one on a free port; `systemctl` never runs.

| Proves | File |
| --- | --- |
| The unit's exact text and each designed directive | `test_unit_text.py` |
| Start order, settle before listen, each refusal's 78, stop, the status socket | `test_spark_service.py` |
| Each exit status's state, lock, grant-record and wrong-machine causes: 78 for the path or the machine, 75 for the rest | `test_spark_service_exits.py` |
| The unit written through an exclusive temporary of a random name; links, folders and others' files refused and left | `test_unit_install.py` |
| `serving` only once the Studio answers, a taken port, a stop before listening, the public origin on loopback | `test_spark_service_listen.py` |
| Lane cases 1 to 7 through the service | `test_spark_lane_crash.py` |
| Lane cases 34 to 37: an older host, the private state root, the command and the worker as the service's child, old processes never signalled | `test_spark_service_host.py` |
| The commands on both homes, with systemd and the listener stood in | `test_cli_service.py` |
| `service start`'s watch, each status state, the public origin in the unit, status and doctor, hostile values | `test_cli_service_watch.py` |
| `serve` and doctor in a child without Torch or the Mac's packages | `test_spark_imports.py` |
