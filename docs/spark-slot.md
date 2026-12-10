# DGX Spark GPU slot

On the DGX Spark the host lends its GPU to one studio at a time, Voices or local-image, through its
`serve.py gpu-slot` command. The Voices service asks for the slot under a grant, binds its one
[worker](spark-worker.md) to it and gives it back. `voices.spark.slot_cli` makes each call and reads its reply;
`voices.spark.grant` records the grant before the first ask and settles it. Neither runs on the Mac.

## Calls

| `SlotCli` method | Arguments after `gpu-slot` | Typed answers |
| --- | --- | --- |
| `reserve(grant)` | `reserve --owner voices --grant G --pid P --json` | `Admit`, `Wait`, `Refuse`, `SlotUncertain` |
| `bind(grant, worker_pid)` | `reserve --owner voices --grant G --pid P --worker-pid W --json` | `Admit`, `Wait`, `Refuse`, `SlotUncertain` |
| `release(grant)` | `release --owner voices --grant G --json` | `Released`, `Wait`, `SlotUncertain` |
| `status()` | `status --owner voices --json` | `SlotStatus`, `SlotUncertain` |

`P` is always the service's own process id: the host checks that it is the command's parent, so no caller can
pass another. `W` must be a direct child of the service, started after the reserve was admitted, leading its own
process group and holding no GPU context yet. Grants are `voices-<uuid4>`; a malformed grant or worker id raises
`ValueError` before anything runs.

Each call runs `/usr/bin/python3 -B ~/.local/share/dgx/runtime/serve.py gpu-slot ...` as an argument vector: no
shell, stdin `/dev/null`, the service's environment, stderr shared with the service (it reaches the service's
journal and is never parsed), other descriptors closed. A call is bounded at 5 s, above the host's own 4 s budget,
and at 64 KiB of stdout; a command that overruns either is killed and reaped before the call returns. When
`serve.py` is missing, nothing runs and the answer is uncertain.

## Replies

A reply counts only when the command exits 0 and prints exactly one line holding one UTF-8 JSON object, without
repeated keys, NaN or Infinity, with exactly the keys the contract fixes, owner `voices` and the grant asked:

| Reply | Keys | Answer |
| --- | --- | --- |
| admit | `decision`, `owner`, `grant` | `Admit(grant)` |
| wait | `decision`, `owner`, `grant`, `code`, `reason`; `code` is `gpu_in_use`, `host_changing` or `dgx_custody_unresolved` | `Wait(grant, code, reason)`, from any of the three calls |
| refuse | the same five keys; `code` is `unsupported_request` | `Refuse(grant, reason)`, from reserve and bind only |
| released | `decision`, `owner`, `grant` | `Released(grant)` |
| status | `decision`, `state`, `grant`, `owner`, `waiting_owners`, `reason` | `SlotStatus` |

A status is accepted only when its fields agree: `state` is `vacant`, `held`, `busy` or `unresolved`; `grant` is
a Voices grant when the state is `held` (then `owner` is `voices`) and null otherwise; `busy` names `local-image`
or no owner; `vacant` and `unresolved` name none; `waiting_owners` is sorted, without repeats or the holder, and
empty when no studio holds the slot. A held status's grant may be an earlier service's: the caller compares it
with its own record. Reasons are the host's words, to show and never to parse; only codes are acted on.

Everything else is `SlotUncertain(operation, grant, reason, exit_status)`: no answer in time, a nonzero exit,
too much output, anything but one JSON object, a reply for another owner or grant, an unknown decision, state or
code, a missing or extra key, a refuse to a release. Its reason carries the host's text only when an exit-1 reply
is exactly `{"decision":"error","code":"dgx_lane_error","reason"}`, or an exit-2 reply the same with
`invalid_arguments`. Uncertain is never an admit or a release, because the host may have acted: the caller keeps
its record and asks again with the same grant. That is safe because the host treats a same-grant reserve from the
same service as the same request and confirms the release of a grant it does not hold. A reserve from a new
service process under an earlier grant answers `dgx_custody_unresolved`, so a restarted service releases an
earlier grant and never reserves with it again.

## Hosts before revision 3

A host before the revision that admits Voices refuses its reserve ("Unsupported gpu-slot owner 'voices'; only
'local-image' is admitted") and exits 2 on `release` and on `status --owner`. The client answers `Refuse`, then
`SlotUncertain` with the host's `invalid_arguments` reason; a four-key status without `owner` and
`waiting_owners` is uncertain with its own reason. Nothing settles on such a host, so the record stays.

## Grant record

```text
~/.local/state/voices/     this user's, mode 0700
  spark/                   mode 0700
    model.lock             the service lock
    grant.json             mode 0600, the recorded grant
```

Nothing goes under `~/.local/state/voices/compute`: until DGX retires its legacy check, anything there but
`admission.lock` makes every reserve, of both studios, answer `dgx_custody_unresolved`. The host also needs the
root to be this user's with mode exactly 0700. `SparkState.prepare()` creates missing folders that way and raises
`SparkStateError` for a link, a non-directory, another user's folder or another mode, without repairing it.

`ServiceLock.try_take(state)` takes `model.lock` with a non-blocking exclusive `flock` and returns None while
another process holds it. Its descriptor is close-on-exec; the service passes it to its worker explicitly, so the
lock stays taken until every process of that service is gone. `ServiceLock.take(state, stop, every=1)` tries every
second until it gets the lock, signalling no one, or returns None once `stop` is set. `Grants` reads, records and
settles only while the lock is held.

`grant.json` is one JSON line: `schema` 1, `grant`, `recorded_at` (ISO 8601 with offset), `boot_id` (the Linux
boot id) and `service_pid`, for the operator; the service never signals a recorded process. `Grants.record()`
raises `GrantUnsettledError` while a record exists. Otherwise it writes `.grant.json.new` with mode 0600, flushes
it, links it as `grant.json` (failing rather than replacing a record), unlinks the temporary name and flushes the
folder; only then does it return the record for the first reserve. A crash at any step leaves no record or a whole
one, and the next `record()` removes a leftover temporary name. A record that is not a regular file, exceeds
4 KiB or does not decode to exactly those keys and types raises `GrantRecordError` and is left for an operator.

A record found when a service starts belongs to an earlier one: it is settled, never adopted, and no worker
starts while it stays. The [lane](spark-lane.md) owns when grants are recorded, asked, bound and settled.

## Settle

`settle(record, within, interval=0.25)` releases the record's grant. On `Released` it re-reads the record,
removes it only if it still holds that grant and flushes the folder. On any other answer it repeats after
`interval` while another call could still end, at the client's timeout, within `within` seconds of the start,
then returns the last answer with the record kept; `within=0` makes exactly one try. It needs the held lock. The
caller reaps its worker, [whole group and all](spark-worker.md#ending-the-whole-group), first: the host answers
wait while the recorded worker runs, a zombie counts as running, and it cannot see what the worker left behind.

`settle_after_stop(state, cli, within)` is what runs once a service has stopped. While the lock is taken (the
service, or a worker it left, still runs) it does nothing and returns `lock_held`. Otherwise it takes the lock,
settles the recorded grant with 0.25 s retries within `within` seconds and gives the lock back, returning
`nothing_recorded`, `released` or `kept` (the record stays) with the host's last answer.

## Test host

`tests/fakes/fake_gpu_slot.py` is a standard-library model of the host's `gpu-slot` for this contract.
`tests/fakes/slot_host.FakeSlotHost` installs it as `<home>/.local/share/dgx/runtime/serve.py`, keeps its state
and call log under `<home>/state/dgx`, and hands out a `SlotCli` that runs it as a real subprocess
(`cli(subprocess=True)`) or in process with this process as parent (`cli()`). A test can change the host's
revision, posture, start intent, custody flag and foreign GPU processes; move its clock or reboot it; let
local-image hold the slot or wait for it (waiters expire after 35 s); publish or withdraw a handover notice (live
for 30 s), unreadable ones included; act between calls through `after_call`; and queue per-call faults: a hang or
any output before or after the host's own effect, exit-1 and exit-2 error replies, every wait reason in
`slot_host.WAIT_REASONS`, a refuse, stderr noise or a four-key status.

The model is built from our reading of the host design. It checks the client against that reading, not against
the host itself.
