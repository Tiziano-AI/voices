# DGX Spark service

Spark's systemd user unit `voices.service` runs Studio, [jobs](jobs.md) and the [GPU lane](spark-lane.md)
in one process, `voices serve`. Use the existing Studio if [ready](#status). For operators:
[first install](#first-install) · [host maintenance](#host-maintenance). Mac uses `voices ui` instead.

## What it is built from

`voices.cli_service` dispatches to `voices.spark`: `places` resolves paths and prerequisites,
`service` runs the listener, `unit` writes its definition, `systemctl.UserUnit` talks to the manager,
and `service_status.read_status` combines that reading with the [client probe](spark-cli.md) and local
state for status and doctor. Only service and settlement code runs DGX's `gpu-slot`; neither imports
Torch or MLX.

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

## First install

For the host operator provisioning a **new** Spark, not for opening Studio:

1. Establish that this is a fresh host. For an existing installation, listener, unit or recorded grant,
   use [host maintenance](#host-maintenance) instead.
2. Provide the [installed CLI](../devtools/README.md#repository-and-global-command), check
   `voices --json service status` and follow [offline prerequisites](spark-engine.md#offline-prerequisites)
   to build the locked engine and check the pins. Resolve
   `voices --json doctor` refusals before starting. Unit installation doesn't supply engines or models.
3. Run `voices service install` with the intended [origin](#public-origin), if any. This writes
   and enables the unit; it doesn't start it. Verify the loaded unit below, run `voices service start`,
   then check status, restarts and the answering listener before handing it over.

## Host maintenance

Only the authorized host operator changes the service, engine, unit or access.

1. Inspect `voices --json doctor` and `voices --json service status`. Check the user, unit file, load and
   active states, restarts, listener, [origin](#public-origin) and grant. Independently compare
   `systemctl --user show voices.service -p FragmentPath -p NeedDaemonReload -p DropInPaths -p ExecStart`
   with the intended unit and executable. Voices doesn't compare the loaded unit to the file.
   Check the [answering listener](#status) too: the manager's main PID should own the socket.
2. Before stop, restart, replacement or uninstall, coordinate a quiet interval with everyone submitting
   work. Keep new requests out, let open requests and jobs finish and [resolve lost replies](spark-cli.md#waiting-for-a-job).
   Recheck activity, status and `body.queue` just before stopping: no `waiting` or `running` (includes publishing);
   investigate `stalled`, `cancels_held` or `problems`. A snapshot can't block new work or count every request.
   If quiet or identity is uncertain, defer. **Stop does not drain requests or jobs.**
3. After `voices service stop` recheck status. Confirm the unit stopped and listener gone. Check
   `stopped.given_back` when available, `grant.recorded` and `grant.problem`: settlement can leave a kept grant or
   a leftover record. If needed, use `voices service settle` while stopped (an authorized start also settles).
   Never delete records. Confirm no outstanding grant, record or inspection problem before changing the unit.
4. On reinstall, preserve the intended `--public-origin` explicitly; omission removes it. Before and after `voices service start`,
   recheck the loaded unit and status; verify zero measured restarts, the answering listener's identity,
   roots, origin, queue and grant before resuming use. After removal check the unit, listener and grant are gone.
   On an error reconcile actual state before any further action.

## Stop

On `SIGTERM` or `SIGINT`, `voices serve` exits `0` immediately via `os._exit(0)` without waiting for startup
settlement, open requests or active jobs: the process's death is the cut-off, and systemd then runs `ExecStopPost`
(`voices service settle --after-stop --within 25`), which kills every remaining branch in `C` (`cgroup.kill`), takes
`model.lock`, proves `C` empty and attempts settlement within `25 s`. Its exit does not prove release.
[Recovery](jobs.md#recovery) can rerun unfinished stages but reconciles publication by identity.

## Exit statuses

| Status | When | systemd |
| --- | --- | --- |
| `0` | Exited immediately on `SIGTERM`/`SIGINT` | Done |
| `78` | Refused (`service_refused`, incurable): wrong home; `voices serve` started outside `voices.service` or not alone in `C/service`; unsafe state/lock path (link, wrong type/owner/mode, permission denied); corrupt grant/settle record; invalid `--public-origin`; missing FFmpeg, speech engine, worker file (`main.py`/`engines.py`/`confine.py`), Studio bundle or incomplete/unrecorded/missing checkpoint | Not restarted (`RestartPreventExitStatus`) |
| `75` | Retryable (`spark_state_unavailable`): transient I/O/disk/lock error opening state, lock, grant/settle record or checkpoint tree cache; unreadable systemd manager/kernel identity evidence; earlier instance still holding lock/cgroup or grant not yet confirmed released | Restarted |
| `70` | Deliberate custody exit: a slot command could not start or did not end within its bound, a lane thread died, or the grant record was replaced externally | Settled by `ExecStopPost`, then restarted |
| `1` / `5` / other | Listener ended (`1`), port taken (`5`) or unexpected failure | Settled by `ExecStopPost`, then restarted |

## Status

On either home, `voices --json edge get /api/service` probes the listener (Mac: use
`--base-url http://127.0.0.1:PORT` for another port). Require HTTP `status` 200. Compare `body.home`,
`version`, `source_sha256`, `library`, `outputs` and `public_origin` with the intended Studio and inspect
[`body.queue`](studio-jobs.md). The probe doesn't enforce a match. The listener reports its digest at app
construction; `doctor` reports the invoking CLI's `runtime.voices_version` and `runtime.source_sha256`
at observation. Neither identifies a Git commit.

The service prints `<stage>: <words>` to stderr (the journal) and sends `STATUS=<line>` to systemd (`settling`,
`starting`, `serving`, `stopping`, `refused`), removing `NOTIFY_SOCKET` from the environment before workers start.

On Spark, `voices --json service status` returns the status directly (`service` in doctor). It reads systemd,
the listener, unit origin, grant, settlement and linger state without running `gpu-slot`. Its `listener`
reports URL, reachability, version and any problem, not source or roots.
For a stopped or failed unit, `stopped` distinguishes GPU given back (`given_back: true`, noting any leftover record)
from grant kept (`given_back: false`, with `grant`, `reason` and `recover` command).
A null `stopped` gives no verdict. No recorded grant is not evidence that a loaded worker handed one back
or that the GPU host restored a displaced workload.

- `systemd.restarts`: zero is measured; `null` means no valid count. Only `loaded` and `not-found`
  load states allow interpretation of the active state. Even `not-found` can be active or failed.
- `unit_file.installed` means this user's regular file at the install path. `unit_file.problem` names
  an obstruction or inspection failure. Voices doesn't follow links, even to a working unit. It leaves
  a mask (link to `/dev/null`) in place and names `systemctl --user unmask voices.service`.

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

`--public-origin https://studio.example.com` allows one exact literal-safe HTTPS origin in addition to
loopback (invalid: `install` exit 2, `serve` exit 78). The bind stays `127.0.0.1:8765`. This option does **not**
publish Studio, create a proxy, authenticate users or grant access. The host controls those separately.

Compare the intended origin with `public_origin.unit` (install file) and `public_origin.admitted` (listener)
in status or Spark doctor. With no answer, `admitted: null` says nothing about configuration.
**Omitting the flag on reinstall removes the setting.** Follow [host maintenance](#host-maintenance).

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
- `voices service stop`: immediate [stop](#stop) and status, not a drain. Both `start` and `stop` require
  this user's regular unit file. Follow [host maintenance](#host-maintenance), including before uninstall.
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
- `voices release`: request GPU return once idle instead of waiting out the [quiet period](spark-lane.md)
  (if busy, after the queue empties; `service_not_running`, exit 3 if stopped). It doesn't stop Studio,
  drain requests, cancel jobs or confirm return.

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
