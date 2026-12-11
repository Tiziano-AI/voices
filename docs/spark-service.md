# DGX Spark service

On a DGX Spark the Studio, its job queue and the GPU lane run as one long-lived process, `voices serve`, which this
user's systemd manager runs as `voices.service`. The Mac has no service: there `voices ui` runs the Studio, and the
service commands refuse, naming `voices ui`. On a Spark `voices ui` refuses, naming `voices service start`, and a
Studio that loses its service says to run that command. The [lane](spark-lane.md) owns the grant and the worker; the
[jobs](jobs.md) own the queue.

## What it is built from

| Part | Module | Contract |
| --- | --- | --- |
| Places | `voices.spark.places` | `SparkPlaces.default()`: every path below. `check(places)` checks FFmpeg, engine, worker files (`main.py`, `engines.py`, `confine.py`), checkpoints and Studio bundle. |
| Service | `voices.spark.service` | `run_service(places, parts, stop, public_origin=None) -> int` settles, checks, starts `CustodyLane` and serves until `stop`; `serve(public_origin)` runs it and exits via `os._exit`. |
| Status | `voices.spark.service_status` | Stages, status line and `read_status(places, unit)`: one reading of systemd, listener, unit origin, grant/settle state (`stopped`) and lingering. |
| Unit | `voices.spark.unit` | `unit_text(voices, public_origin=None)`: the unit file, each directive with its reason; `named_origin(text)` reads back the public origin. |
| systemd | `voices.spark.systemctl` | `UserUnit(run)`: `show()` and `act(...)` through `systemctl --user`; tests inject `run`. |
| Client | `voices.spark.client` | `ServiceClient(port)` and `probe(port)`: requests to the listener, never a model ([Spark CLI](spark-cli.md)). |
| Commands | `voices.cli_service` | `serve`, `service ...` and `release`. |
| Doctor | `voices.spark.doctor` | The Spark's doctor sections. |

Nothing here imports Torch or MLX, and nothing outside the service/settle custody boundary runs DGX's `gpu-slot`.

## Places

| What | Where |
| --- | --- |
| Library | `~/.voices`, or `VOICES_LIBRARY` |
| Outputs | `~/.local/share/voices/outputs` |
| State | `~/.local/state/voices/spark/`: `model.lock`, `grant.json`, `settle.json`, `jobs/`, `worker/`; root and `spark/` are mode exactly `0700` and hold nothing else of Voices |
| Speech engine | `~/.local/share/voices/engines/f-5151-d72545d4dfa8/bin/python`, locked environment built by `voices engine install` ([engine](spark-engine.md)) |
| Checkpoints | DGX's `~/.local/share/dgx/models/hub`, read offline by path; `voices model fetch --download` completes missing/unrecorded pins ([how](spark-engine.md#voices-model-fetch---download)) |
| GPU host | DGX's `serve.py`, run as `/usr/bin/python3 -B serve.py gpu-slot ...` with no shell; its handover notice |
| Listener | `127.0.0.1:8765`, whatever [public origin](#public-origin) it admits |

## Start

`voices serve` starts in this order and notifies systemd `READY=1` only at the end:

1. **Settle before serving (`settle_at_start`).** Say `settling`; authenticate as `voices.service`'s main process alone
   in `C/service`; prepare `~/.local/state/voices/spark` (refusing links, wrong owner or non-`0700` mode without
   repairing); take `model.lock`; prove every cgroup branch under `C` empty without killing; release or read-only
   reconcile any recorded grant within `25 s` ([slot](spark-slot.md#settle)). Anything but `Started` exits without
   serving (`78` for incurable refusal/corruption, `75` for transient state/lock/host failures).
2. **Check this machine.** Say `starting`; check FFmpeg, the locked speech engine, all three worker files (`main.py`,
   `engines.py`, `confine.py`), every pinned checkpoint snapshot (transient I/O errors exit `75`) and the Studio bundle.
3. **Build the Studio and start the lane.** Finish/undo interrupted publications and recover jobs (`queue.problems`
   surfaces items left in place, never refusing start); start `CustodyLane`.
4. **Listen and notify ready.** Bind `127.0.0.1:8765` (never trusting forwarding headers). Once the socket accepts,
   say `serving`, send `READY=1`, and enable `Custodian` watchdog pings (`WATCHDOG=1`).

## Stop

On `SIGTERM` or `SIGINT`, `voices serve` exits `0` immediately via `os._exit(0)` without waiting for startup
settlement, open requests or active jobs: the process's death is the cut-off, and systemd then runs `ExecStopPost`
(`voices service settle --after-stop --within 25`), which kills every remaining branch in `C` (`cgroup.kill`), takes
`model.lock`, proves `C` empty, releases or reconciles the grant within `25 s` from entry and never fails the unit.

## Exit statuses

| Status | When | systemd |
| --- | --- | --- |
| `0` | Stopped cleanly on `SIGTERM`/`SIGINT` | Done |
| `78` | Refused (`service_refused`, incurable): wrong home; `voices serve` started outside `voices.service` or not alone in `C/service`; unsafe state/lock path (link, wrong type/owner/mode, permission denied); corrupt grant/settle record; invalid `--public-origin`; missing FFmpeg, speech engine, worker file (`main.py`/`engines.py`/`confine.py`), Studio bundle or incomplete/unrecorded/missing checkpoint | Not restarted (`RestartPreventExitStatus`) |
| `75` | Retryable (`spark_state_unavailable`): transient I/O/disk/lock error opening state, lock, grant/settle record or checkpoint tree cache; unreadable systemd manager/kernel identity evidence; earlier instance still holding lock/cgroup or grant not yet confirmed released | Restarted |
| `70` | Deliberate custody exit: a slot command could not start or did not end within its bound, a lane thread died, or the grant record was replaced externally | Settled by `ExecStopPost`, then restarted |
| `1` / `5` / other | Listener ended (`1`), port taken (`5`) or unexpected failure | Settled by `ExecStopPost`, then restarted |

## Status

The service prints `<stage>: <words>` to stderr (the journal) and sends `STATUS=<line>` to systemd (`settling`,
`starting`, `serving`, `stopping`, `refused`), removing `NOTIFY_SOCKET` from the environment before workers start.

`voices service status` reads once without mutating: `systemctl --user show voices.service`, `GET /api/service`, the
unit file's public origin, `grant.json` and `settle.json`, and `/var/lib/systemd/linger`. It never runs `gpu-slot`.
When stopped, `stopped` distinguishes the two states: GPU given back (`given_back: true`, noting any leftover record)
or grant kept (`given_back: false`, with `grant`, `reason` and `recover` command).
The JSON field `systemd.restarts` is `null` if systemd supplies no valid restart count; zero is a measured count.
Voices interprets the active state only for `LoadState=loaded` or `not-found`. A missing unit file does not erase
the manager's runtime state: a `not-found` unit can still be active or failed. A mask at the install path is a
symbolic link to `/dev/null`, not a missing file. Voices leaves it in place and names
`systemctl --user unmask voices.service`. In status and doctor, `unit_file.installed` means the install entry
itself is a regular file owned by this user. `unit_file.problem` describes an obstruction or inspection error,
otherwise it is `null`. Even a link to a working unit is not an installation: Voices neither reads its target's
public origin nor manages that unit through the link. The manager and listener can still report a running service.

| State | Meaning |
| --- | --- |
| `not_installed` | No managed unit file and systemd reports both `not-found` and `inactive`; check `unit_file.problem` before installing |
| `serving` | Active and the listener answers |
| `settling`, `stopping` | Active or activating at that stage |
| `starting` | Activating or active and not answering yet |
| `not_answering` | Active and saying `serving`, but the listener does not answer |
| `restarting` | Waiting for systemd's restart delay, or the restart is already queued |
| `failed` | Ended in failure (`78` is a refusal) |
| `stopped` | Not running (`stopped` reports whether the GPU was given back or a grant stays kept) |
| `unknown` | systemd did not answer, left the load or active state missing or blank, or reported a state Voices cannot interpret (including load states `masked`, `error`, `bad-setting`, `stub`, `merged` or an unfamiliar value). Listener reachability is still reported; there is no stopped-GPU verdict. |

## The unit

`voices service install` holds `model.lock` across its grant check and unit write, refusing while the service is active
or any GPU grant is recorded, and writes `$XDG_CONFIG_HOME/systemd/user/voices.service` atomically via an exclusive
random temporary file without following symlinks, refusing non-regular/foreign targets. Each directive carries its reason
as a comment above it (`tests/test_unit_text.py` pins the exact text).

| Directive | Value | Why |
| --- | --- | --- |
| `Type`, `NotifyAccess` | `notify`, `main` | Unit becomes active only once `READY=1` is sent after the Studio answers; only the main process notifies. |
| `TimeoutStartSec` | `90` | Covers start-time settlement (`25 s`), readiness checks, recovery and binding before watchdog begins. |
| `WatchdogSec` | `30` | Main process pings `WATCHDOG=1` each healthy custodian pass while sentinel notice reads stay `<= 5 s` fresh; silence ends the unit and runs `ExecStopPost`. |
| `Restart`, `RestartSec`, `StartLimitIntervalSec`, `StartLimitBurst` | `on-failure`, `3`, `60`, `3` | Restarts after crash, watchdog kill or exit `70`/`75`; [service start](#commands) checks for restarts. |
| `RestartPreventExitStatus` | `78` | Refusals no restart can cure are not retried. |
| `Delegate`, `DelegateSubgroup` | `yes`, `service` | Runs the service in `C/service` so each worker runs in its own `C/worker-<grant>` cgroup. |
| `KillMode`, `TimeoutStopSec` | `mixed`, `30` | `SIGTERM` goes to the service alone so it exits immediately; `ExecStopPost` kills and proves the rest empty. |
| `ExecStopPost` | `-<voices> service settle --after-stop --within 25` | Runs after every stop or crash in `C/.control`, kills remaining branches, proves `C` empty, settles/reconciles the grant and never fails the unit. |
| `OOMPolicy`, `Environment`, `WantedBy` | `continue`, `HF_HUB_OFFLINE=1`, `default.target` | Keeps serving if the kernel OOM-kills a worker; forces offline checkpoints; starts at boot with lingering. No `NoNewPrivileges=` because DGX `gpu-slot` invokes `sudo`. |

## Public origin

`voices service install --public-origin https://studio.example.com` adds `--public-origin <origin>` to `ExecStart` so
the Studio admits that one proxied `https://` origin while still binding only `127.0.0.1:8765`. Only one exact
literal-safe `https://` origin is accepted (`invalid_input` exit `2` on `install`, exit `78` on `serve`). Stop the
service before reinstalling to change or remove `--public-origin`. `status` and `doctor` report both
`public_origin.admitted` and `public_origin.unit`.

## Commands

All refuse on a Mac with `wrong_home` (exit `2`; `serve` exits `78`).

- `voices serve [--public-origin URL]`: run the service (unit only; refuses `--json`).
- `voices service install [--public-origin URL]`: take `model.lock`, verify the unit is stopped and no grant is
  recorded (`service_running` exit `2` / `grant_unsettled` exit `5`), write unit, `daemon-reload`, `enable`. A held
  lock also prevents a first install; the refusal does not require an existing unit file. A link, another user's
  file or any other non-regular entry is named and refused before the lock is taken, and left as it is.
- `voices service start`: refuse before `reset-failed` or `start` if systemd reports a load state other than
  `loaded`. Start an inactive, disabled unit with zero restarts directly: systemd may unload it between commands.
  Otherwise run `reset-failed` and verify that the unit is still loaded and the restart count is zero. After
  issuing `start`, watch up to `10 s` for an active unit and an answering listener with zero observed restarts.
  A missing or invalid count at that point means startup **could not be confirmed**: the command reports the
  observed status and exits `5`, but the service may already be running with a GPU grant. Check
  `voices service status`. A `Type=notify` failure reports the unit's status text when available.
- `voices service stop`: stop the unit (triggering `ExecStopPost` settlement) and report status. Both `start` and
  `stop` require this user's regular unit file. Check `voices service status` before installing: systemd
  may still be running the service.
- `voices service status`: read unit, listener, origin, grant/stopped state and linger status.
- `voices service settle [--within 25] [--after-stop]`: operator settle refuses while the service holds `model.lock`
  (`service_running`, exit `2`) and exits `5` (`grant_unsettled`) if kept; `--after-stop` is the unit's `ExecStopPost`
  caller (`C/.control`), refuses outside it (`service_control`, exit `5`) and exits `0` even when a grant stays kept.
- `voices service uninstall`: with this user's regular unit file, stop outside `model.lock` so `ExecStopPost` can settle.
  Under the lock, verify the unit is stopped and no grant is recorded. Run `reset-failed` **only if failed**, then
  disable, unlink and `daemon-reload`. Recheck the file after waiting for systemd and before removal. If it changed,
  inspect status: stop or disable may already have run. With an absent or obstructed path, do not change a unit from a
  different install. A running service or held lock refuses with `service_running` (exit `2`); a recorded grant
  refuses with `grant_unsettled` (exit `5`), even if `model.lock` is absent. If the unit file is absent but systemd
  still knows a stopped or failed unit, uninstall refuses with `service_control` (exit `5`); inspect
  `systemctl --user show voices.service -p FragmentPath
  -p ActiveState`. Only `not-found` and `inactive` with no grant or held lock means nothing to remove. A no-op
  uninstall creates neither the state directory nor a lock file. For a stopped service's recorded grant, use
  `voices service settle`; never delete its record by hand.
- `voices release`: ask the running service to release the GPU once idle (`service_not_running`, exit `3` if stopped).

## Doctor

On a Spark, `voices --json doctor` reports `home: "spark"`, library, runtime, `outputs`, `studio_bundle`, `ffmpeg`,
`models`, `engine` (including all three `worker_files`), `service` (status document) and `refusals`. It asks the GPU
host nothing, starts no worker and imports no Torch.

## Tests

| Proves | File |
| --- | --- |
| Exact unit directives, comments and public origin | `test_unit_text.py`, `test_unit_install.py` |
| Start order, `settle_at_start`, `READY=1`, refusals (`78`), transient exits (`75`), listener and public origin | `test_spark_service.py`, `test_spark_service_exits.py`, `test_spark_service_listen.py`, `test_spark_service_host.py` |
| CLI `service install/start/stop/status/settle/uninstall`, `Type=notify` failures and `release` | `test_cli_service.py`, `test_cli_service_watch.py`, `test_cli_service_settle.py` |
| Torch-free / MLX-free Spark import isolation | `test_spark_imports.py` |
