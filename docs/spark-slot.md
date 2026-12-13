# DGX Spark GPU slot

On the DGX Spark the host lends its GPU to one studio at a time, Voices or local-image, through its
`serve.py gpu-slot` command. The Voices service asks for the slot under a grant, binds its one
[worker](spark-worker.md) to it and gives it back. `voices.spark.slot_cli` makes each call and reads its reply;
`voices.spark.grant` and `voices.spark.custody.{grant_store,settle}` own the state root, service lock, grant record,
settle note and dead-instance settlement. Neither runs on the Mac.

## Calls

| `SlotCli` method | Arguments after `gpu-slot` | Typed answers |
| --- | --- | --- |
| `reserve(grant)` | `reserve --owner voices --grant G --pid P --json` | `Admit`, `Wait`, `Refuse`, `SlotUncertain` |
| `bind(grant, worker_pid)` | `reserve --owner voices --grant G --pid P --worker-pid W --json` | `Admit`, `Wait`, `Refuse`, `SlotUncertain` |
| `release(grant)` | `release --owner voices --grant G --json` | `Released`, `Wait`, `SlotUncertain` |
| `status()` | `status --owner voices --json` | `SlotStatus`, `SlotUncertain` |

`P` is the service's own PID (host checks parent identity); `W` is a direct child started after reserve `Admit`,
leading its own process group and holding no GPU context yet. Grants match `voices-<uuid4>`.

Each call runs `/usr/bin/python3 -B ~/.local/share/dgx/runtime/serve.py gpu-slot ...` with no shell, stdin `/dev/null`,
stderr shared with the service, other descriptors closed, bounded at `5 s` (above the host's `4 s` budget) and
`64 KiB` stdout. Overrunning either bound kills and reaps the child. Missing `serve.py` returns `SlotUncertain`.

## Replies

A reply counts only on exit `0` with one UTF-8 JSON object line, no duplicate keys, no NaN/Infinity, and exact keys
matching owner `voices` and the asked grant:

| Reply | Keys | Answer |
| --- | --- | --- |
| admit | `decision`, `owner`, `grant` | `Admit(grant)` |
| wait | `decision`, `owner`, `grant`, `code`, `reason` (`gpu_in_use`, `host_changing`, `dgx_custody_unresolved`) | `Wait(grant, code, reason)` |
| refuse | same five keys (`code: unsupported_request`) | `Refuse(grant, reason)` (reserve/bind only) |
| released | `decision`, `owner`, `grant` | `Released(grant)` |
| status | `decision`, `state`, `grant`, `owner`, `waiting_owners`, `reason` | `SlotStatus` |

Status fields must agree (`vacant`, `held` with Voices' grant/owner, `busy` with another studio or null, `unresolved`;
`waiting_owners` sorted, distinct, excluding the holder). Everything else is `SlotUncertain(operation, grant, reason,
exit_status)`, carrying the host's error `reason` only for exact exit-1 `dgx_lane_error` or exit-2 `invalid_arguments`
envelopes. `SlotUncertain` never admits and never confirms a release.

A host before revision 3 refuses `reserve` (`Refuse`) and exits `2` on `release` and `status --owner` (`SlotUncertain`);
four-key status is rejected as uncertain, so nothing settles prematurely and the record stays.

## Grant record and settle note

```text
~/.local/state/voices/     this user's, mode 0700
  spark/                   mode 0700
    model.lock             the service lock (flock)
    grant.json             mode 0600, recorded grant
    settle.json            mode 0600, last settle note
```

Nothing goes under `~/.local/state/voices/compute`. `SparkState.prepare()` creates missing folders with mode `0700`
and refuses symlinks, wrong type/owner or other modes without repairing (`SparkStateError`, exit `78`; transient I/O
errors raise `SparkStateUnavailableError`, exit `75`). `ServiceLock.try_take(state)` acquires non-blocking exclusive
`flock` on `model.lock`; workers inherit that descriptor explicitly so the lock stays held while any worker lives.

`GrantStore` (`voices.spark.custody.grant_store`) requires the held lock:
- `grant.json`: one JSON line (`schema: 1`, `grant`, `recorded_at`, `boot_id`, `service_pid`), written to
  `.grant.json.new` (`0600`), fsynced, hard-linked without replacing (`GrantUnsettledError` if one exists), unlinked
  and directory-fsynced before the host first hears of the grant. A write failing mid-way raises `RecordNotFlushed`
  carrying `grant` so the caller settles it unused. `peek(state)` reads without the lock.
- `settle.json`: one JSON line (`schema: 1`, `grant`, `released`, `pending`, `reason`, `boot_id`, `at`; `<= 8 KiB`,
  rejecting `released && pending`), atomically replaced via `.settle.json.new`. `last_settle(state)` reads without the
  lock and propagates `GrantRecordError`/`OSError` rather than treating unreadable notes as absent.
  - Before sending `gpu-slot release`, both `Custodian` and `settle` durably write `pending=True, released=False`.
    If writing `pending=True` fails, no `release` is sent.
  - On `Released` (or read-only reconciliation confirming the grant is not held), `released=True, pending=False` is
    persisted before `grant.json` is unlinked, anchoring cross-restart hold-off (`LastSettle.since`) on the boot-time
    clock and letting `voices service status` distinguish the two stopped states.

## Settle

`voices.spark.custody.settle` implements dead-instance settlement for three callers under `model.lock`:

1. **Stop-time settle (`settle_after_stop`, `voices service settle --after-stop --within 25`):** authenticates as
   `voices.service`'s `ExecStopPost` control process in `C/.control`, sends `cgroup.kill` to `C/service` and every
   other branch except `.control` until `model.lock` is acquired, proves the census (`C/.control` holds itself alone),
   releases/reconciles the grant and removes `grant.json`. It alone kills, and never raises so systemd does not fail
   the unit.
2. **Start-time settle (`settle_at_start`):** authenticates as `voices.service`'s main process alone in `C/service`,
   acquires `model.lock`, proves the census (never killing, even with no grant recorded), releases/reconciles any
   recorded grant and returns `Started(lock, settled)` only when clean (any `cleanup` failure converts to `Kept`).
3. **Operator settle (`settle_by_operator`, `voices service settle`):** refuses while `model.lock` is held
   (`Refused`), reads `C` from outside without killing, and releases/reconciles the recorded grant.

A record from an earlier `boot_id` skips the census (its processes cannot be alive). If `settle.json` already records
`released=True` for the grant, only `grant.json` removal is retried (zero host calls). If `settle.json` records
`pending=True` (or a `release` returns `SlotUncertain`), settlement reconciles read-only via `gpu-slot status`:
- `vacant`, `busy` or `held` for another grant: confirms the grant is gone without sending another `release`, persists
  `released=True` and removes `grant.json`.
- `held` for the exact recorded grant: confirms it is still held, proves the census and sends `release`.
- `unresolved` or `SlotUncertain`: retains `grant.json` and `pending=True` (`Kept`) without sending another `release`.

## Test host

`tests/fakes/fake_gpu_slot.py` and `tests/fakes/slot_host.FakeSlotHost` model `serve.py gpu-slot` in-process or as a
real child subprocess (`cli(subprocess=True)`), supporting revision 2/3, waiters, handover notices and per-call faults
(`hang`, `output`, `error`, `wait`, `refuse`, `four_key_status`, noisy stderr). It checks Voices against our reading
of the host contract. Only a separate, authorized run on the target Spark can verify the actual host.
