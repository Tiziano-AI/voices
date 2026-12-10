"""A stand-in for DGX's ``serve.py gpu-slot`` on one DGX Spark, for tests of Voices' slot client and lane.

It keeps the contract ``docs/spark-slot.md`` reads, for owners ``voices`` and ``local-image``, as the host design's
revision 3 gives it, or as the host before it with ``revision`` 2. Strict argv and ``-B``; one UTF-8 JSON line on
stdout; ``--pid`` must be the command's parent; a bound worker must be a live direct child of the studio that leads
its own process group and was started after the grant; the same grant asked again by the same studio is admitted
without a second acquisition; a grant whose studio exited is answered only by its release; a release of a grant the
host does not hold is acknowledged; a studio waiting behind the other is stamped as a waiter for 35 seconds; a
handover notice for a grant holds its bind back for 30 seconds and its release clears it. Whether a release passed
the slot to a waiter, kept the shared services yielded or returned them is logged, never told on the wire.

``slot_host.FakeSlotHost`` installs it as ``<home>/.local/share/dgx/runtime/serve.py`` with its state in
``<home>/.local/state/dgx``, beside the handover notice; changes that state; queues faults for coming calls; and
runs the same :func:`handle` in process. Every call is logged with the host's clock, which only tests move. As a
script it needs only the standard library.
"""

import copy
import fcntl
import json
import os
import re
import stat
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

OWNERS = ("local-image", "voices")
NOTICE_SECONDS = 30.0
WAITER_SECONDS = 35.0
MAX_NOTICE_BYTES = 64 * 1024
STATE = "fake-gpu-slot.json"
LOG = "fake-gpu-slot.log"
LOCK = "fake-gpu-slot.lock"
NOTICE = "gpu-slot-handover.json"
NOTICE_KEYS = frozenset(("grant", "requested_by", "requested_at", "reason"))
OLDER_HOST = "Unsupported gpu-slot owner 'voices'; only 'local-image' is admitted"
STATUS_OPTIONS = "gpu-slot status accepts no --owner, --grant, --pid, or --worker-pid"
WARM_WITHOUT_GRANT = "Warm --worker-pid requires an existing matching live grant for this server"
CONTEXT_BEFORE_BIND = "already holds a GPU compute context before first bind"
HANG_SECONDS = 3600
_GRANT = re.compile(r"[^\s/\\\x00-\x1f\x7f]{1,128}")
State = dict[str, Any]


@dataclass(frozen=True)
class Reply:
    """What the command prints and its exit status; ``hang`` keeps it running until it is killed."""

    exit_status: int
    stdout: bytes
    stderr: bytes = b""
    hang: bool = False


def initial_state(now: float) -> State:
    return {
        "now": now,
        "revision": 3,
        "boot": "boot-1",
        "posture": "vacant",
        "intent": False,
        "unresolved": False,
        "slot": None,
        "waiters": {},
        "gpu_pids": [],
        "faults": {},
        "acquired": [],
        "released": [],
    }


@contextmanager
def edit(host: Path) -> Iterator[tuple[State, bool]]:
    """Hold the host's lock and yield its state, and whether another call held the lock when this one came.

    The state is saved when the block ends without an exception.
    """
    fd = os.open(host / LOCK, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            overlapped = False
        except BlockingIOError:
            fcntl.flock(fd, fcntl.LOCK_EX)
            overlapped = True
        state = json.loads((host / STATE).read_text())
        yield state, overlapped
        temporary = host / (STATE + ".new")
        temporary.write_text(json.dumps(state))
        os.replace(temporary, host / STATE)
    finally:
        os.close(fd)


def handle(host: Path, args: list[str], *, parent: int, options: list[str]) -> Reply:
    """Answer one ``gpu-slot`` command line (the words after ``serve.py``) and log it.

    ``parent`` is the calling process's parent; ``options`` are the interpreter's options before the script.
    """
    with edit(host) as (state, overlapped):
        operation, call = _parse(args)
        fault = None
        if options != ["-B"]:
            reply = _error(2, "invalid_arguments", f"run serve.py as python3 -B serve.py, not with {options}")
        elif isinstance(call, str):
            reply = _error(2, "invalid_arguments", call)
        else:
            queue = state["faults"].get(operation) or []
            fault = queue.pop(0) if queue else None
            reply = _faulted(host, state, operation, call, parent, fault)
        entry = {
            "at": state["now"],
            "operation": operation,
            "args": args,
            "options": options,
            "parent": parent,
            "overlapped": overlapped,
            "fault": fault and fault["kind"],
            "exit_status": None if reply.hang else reply.exit_status,
            "stdout": reply.stdout[:1000].decode("utf-8", "replace"),
        }
        with (host / LOG).open("a", encoding="utf-8") as log:
            log.write(json.dumps(entry) + "\n")
        return reply


def _parse(args: list[str]) -> tuple[str, dict[str, Any] | str]:
    match args:
        case ["gpu-slot", "reserve", "--owner", owner, "--grant", grant, "--pid", pid, "--json"]:
            operation, call = "reserve", {"owner": owner, "grant": grant, "pid": pid, "worker": None}
        case ["gpu-slot", "reserve", "--owner", owner, "--grant", grant, "--pid", pid, "--worker-pid", w, "--json"]:
            operation, call = "bind", {"owner": owner, "grant": grant, "pid": pid, "worker": w}
        case ["gpu-slot", "release", "--owner", owner, "--grant", grant, "--json"]:
            operation, call = "release", {"owner": owner, "grant": grant}
        case ["gpu-slot", "status", "--owner", owner, "--json"]:
            operation, call = "status", {"owner": owner}
        case ["gpu-slot", "status", "--json"]:
            operation, call = "status", {"owner": None}
        case _:
            return "invalid", f"unrecognized arguments: {' '.join(args)}"
    if call["owner"] is not None and call["owner"] not in OWNERS:
        return operation, f"unsupported --owner {call['owner']!r}"
    if "grant" in call and (not _GRANT.fullmatch(call["grant"]) or ".." in call["grant"]):
        return operation, f"invalid --grant {call['grant']!r}"
    for key in ("pid", "worker"):
        if call.get(key) is not None:
            if not call[key].isdecimal() or not 0 < int(call[key]) <= 2**31 - 1:
                return operation, f"invalid process id {call[key]!r}"
            call[key] = int(call[key])
    if call.get("worker") is not None and call["worker"] == call["pid"]:
        return operation, "--worker-pid must differ from --pid"
    return operation, call


def _faulted(host: Path, state: State, operation: str, call: dict[str, Any], parent: int, fault: Any) -> Reply:
    identity = {"owner": call["owner"], "grant": call.get("grant")}
    kind = fault and fault["kind"]
    if kind == "wait":
        return _json(0, decision="wait", **identity, code=fault["code"], reason=fault["reason"])
    if kind == "refuse":
        return _json(0, decision="refuse", **identity, code="unsupported_request", reason=fault["reason"])
    effects = kind in (None, "stderr", "four_key") or fault["after_effect"]
    target = state if effects else copy.deepcopy(state)
    reply = _operate(host, target, operation, call, parent, effects=effects, four_key=kind == "four_key")
    if kind == "hang":
        return Reply(0, b"", hang=True)
    if kind == "output":
        return Reply(fault["status"], bytes.fromhex(fault["stdout"]))
    if kind == "stderr":
        return replace(reply, stderr=bytes.fromhex(fault["stderr"]))
    return reply


def _operate(
    host: Path, state: State, operation: str, call: dict[str, Any], parent: int, *, effects: bool, four_key: bool
) -> Reply:
    owner = call["owner"]
    if state["revision"] < 3:
        if operation == "status" and owner is not None:
            return _error(2, "invalid_arguments", STATUS_OPTIONS)
        if operation == "release" and owner == "voices":
            return _error(2, "invalid_arguments", OLDER_HOST)
        if operation in ("reserve", "bind") and owner == "voices":
            return _answer(call, "refuse", "unsupported_request", OLDER_HOST)
    if operation == "status":
        return _status(state, owner, four_key=four_key)
    if operation == "release":
        return _release(host, state, call, effects=effects)
    return _reserve(host, state, call, parent)


def _reserve(host: Path, state: State, call: dict[str, Any], parent: int) -> Reply:
    owner, grant, pid, worker = call["owner"], call["grant"], call["pid"], call["worker"]

    def wait(code: str, reason: str) -> Reply:
        return _json(0, decision="wait", owner=owner, grant=grant, code=code, reason=reason)

    if pid != parent:
        return wait("dgx_custody_unresolved", f"Cannot verify the studio server: {pid} is not this command's parent")
    if state["unresolved"]:
        return wait("dgx_custody_unresolved", "GPU slot custody is unresolved")
    slot = state["slot"]
    if slot is not None and slot["boot"] != state["boot"] and worker is None:
        state["slot"] = slot = None  # A cold ask clears a slot left from an earlier boot.
    notice = _notice(host)
    if notice == "malformed" and slot is not None:
        return wait("dgx_custody_unresolved", "The handover notice is malformed")
    mine = slot is not None and (slot["owner"], slot["grant"]) == (owner, grant)
    if worker is not None:
        live = mine and slot["server"] == pid and slot["boot"] == state["boot"]
        return _bind(state, call, slot if live else None, notice, wait)
    if state["intent"]:
        return wait("host_changing", "A DGX start is in progress")
    if slot is not None:
        if mine and slot["server"] == pid:
            return _json(0, decision="admit", owner=owner, grant=grant)
        if mine or not _alive(slot["server"]):
            return wait(
                "dgx_custody_unresolved",
                f"Previous {slot['owner']} grant {slot['grant']} server exited on this boot; "
                f"studio must settle via gpu-slot release --grant {slot['grant']}",
            )
        if slot["owner"] != owner:
            state["waiters"][owner] = state["now"]
        return wait("gpu_in_use", f"GPU slot held by {slot['owner']} grant {slot['grant']}")
    if state["gpu_pids"]:
        return wait("gpu_in_use", "Foreign GPU compute processes are running")
    state["waiters"].pop(owner, None)
    before = _children(pid)
    state["slot"] = {"owner": owner, "grant": grant, "server": pid, "worker": None, "boot": state["boot"]}
    state["slot"] |= {"before": before, "bound": False}
    state["acquired"].append({"owner": owner, "grant": grant, "at": state["now"]})
    return _json(0, decision="admit", owner=owner, grant=grant)


def _bind(state: State, call: dict[str, Any], slot: State | None, notice: Any, wait: Any) -> Reply:
    owner, grant, pid, worker = call["owner"], call["grant"], call["pid"], call["worker"]
    if slot is None:
        return wait("dgx_custody_unresolved", WARM_WITHOUT_GRANT)
    if isinstance(notice, dict) and notice["grant"] == grant and _live(notice, state):
        return wait("host_changing", f"Handover requested by {notice['requested_by']}: {notice['reason']}")
    if _process(worker) != (pid, worker) or worker in slot["before"]:
        return wait("dgx_custody_unresolved", f"Worker {worker} is not a verified post-grant direct child")
    if slot["worker"] not in (None, worker):
        return wait("dgx_custody_unresolved", f"Worker {worker} differs from the recorded worker {slot['worker']}")
    if owner == "voices" and slot["worker"] is None and worker in state["gpu_pids"]:
        return wait("dgx_custody_unresolved", f"Voices worker PID {worker} {CONTEXT_BEFORE_BIND}")
    slot["worker"], slot["bound"] = worker, True
    state["waiters"].pop(owner, None)
    return _json(0, decision="admit", owner=owner, grant=grant)


def _release(host: Path, state: State, call: dict[str, Any], *, effects: bool) -> Reply:
    owner, grant = call["owner"], call["grant"]
    slot, notice = state["slot"], _notice(host)
    if notice == "malformed" and slot is not None:
        return _answer(call, "wait", "dgx_custody_unresolved", "The handover notice is malformed")
    if slot is None or (slot["owner"], slot["grant"]) != (owner, grant):
        outcome = "acknowledged"
        clear = slot is None
    else:
        if slot["boot"] == state["boot"] and slot["worker"] is not None:
            if _alive(slot["worker"]) or slot["worker"] in state["gpu_pids"]:
                reason = f"Recorded worker {slot['worker']} is still running"
                return _answer(call, "wait", "dgx_custody_unresolved", reason)
        live = isinstance(notice, dict) and _live(notice, state)
        waiting = [other for other in _waiters(state) if other != owner]
        yielded = state["posture"] == "standing"
        if waiting and not live:
            outcome = "passed_through"
        elif yielded and owner == "voices" and not slot["bound"] and not live:
            outcome = "kept_yielded"
        else:
            outcome = "returned"
        state["slot"], clear = None, True
    if clear and effects and isinstance(notice, dict) and notice["grant"] == grant:
        (host / NOTICE).unlink()
    state["released"].append({"owner": owner, "grant": grant, "outcome": outcome, "at": state["now"]})
    return _json(0, decision="released", owner=owner, grant=grant)


def _status(state: State, owner: str | None, *, four_key: bool) -> Reply:
    slot = state["slot"]
    holder, grant, waiting = None, None, []
    if state["unresolved"] or (slot is not None and (slot["boot"] != state["boot"] or not _alive(slot["server"]))):
        value, reason = "unresolved", "GPU slot custody needs recovery."
    elif slot is not None:
        holder = slot["owner"]
        value = "held" if holder == (owner or "local-image") else "busy"
        grant = slot["grant"] if value == "held" else None
        waiting = [other for other in _waiters(state) if other != holder]
        reason = f"GPU slot held by {holder}."
    elif state["intent"] or state["posture"] == "standing":
        value, reason = "busy", "The shared LLM and embeddings use the GPU."
    else:
        value, reason = "vacant", "GPU slot is vacant."
    doc: dict[str, Any] = {"decision": "status", "state": value, "grant": grant}
    if owner is not None and not four_key:
        doc |= {"owner": holder, "waiting_owners": waiting}
    return _json(0, **doc, reason=reason)


def _waiters(state: State) -> list[str]:
    return sorted(owner for owner, at in state["waiters"].items() if 0 <= state["now"] - at <= WAITER_SECONDS)


def _notice(host: Path) -> dict[str, Any] | str | None:
    """The handover notice, None, or ``"malformed"`` when it fails the host's file or shape checks."""
    path = host / NOTICE
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077 or info.st_nlink != 1:
        return "malformed"
    try:
        doc = json.loads(path.read_bytes()) if info.st_size <= MAX_NOTICE_BYTES else None
    except ValueError:
        return "malformed"
    if not isinstance(doc, dict) or set(doc) != NOTICE_KEYS or type(doc["requested_at"]) not in (int, float):
        return "malformed"
    return doc


def _live(notice: dict[str, Any], state: State) -> bool:
    return state["now"] - notice["requested_at"] <= NOTICE_SECONDS  # The host sets no lower bound.


def _alive(pid: int) -> bool:
    """Whether ``pid`` runs; an exited child not yet reaped (a zombie) does not, as the host reads ``/proc``."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    done = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True)
    return done.returncode == 0 and not done.stdout.strip().startswith("Z")


def _process(pid: int) -> tuple[int, int] | None:
    """A live process's parent and process group, or None."""
    done = subprocess.run(["ps", "-o", "ppid=", "-o", "pgid=", "-p", str(pid)], capture_output=True, text=True)
    fields = done.stdout.split()
    if done.returncode != 0 or len(fields) != 2 or not all(field.isdecimal() for field in fields):
        return None
    return int(fields[0]), int(fields[1])


def _children(pid: int) -> list[int]:
    done = subprocess.run(["pgrep", "-P", str(pid)], capture_output=True, text=True)
    return [int(word) for word in done.stdout.split() if word.isdecimal()]


def _json(exit_status: int, **doc: Any) -> Reply:
    return Reply(exit_status, (json.dumps(doc, ensure_ascii=False) + "\n").encode())


def _answer(call: dict[str, Any], decision: str, code: str, reason: str) -> Reply:
    return _json(0, decision=decision, owner=call["owner"], grant=call["grant"], code=code, reason=reason)


def _error(exit_status: int, code: str, reason: str) -> Reply:
    return _json(exit_status, decision="error", code=code, reason=reason)


def main() -> int:
    host = Path(__file__).resolve().parents[3] / "state" / "dgx"
    options = sys.orig_argv[1 : len(sys.orig_argv) - len(sys.argv)]
    reply = handle(host, sys.argv[1:], parent=os.getppid(), options=options)
    sys.stderr.buffer.write(reply.stderr)
    sys.stderr.flush()
    if reply.hang:
        time.sleep(HANG_SECONDS)
    sys.stdout.buffer.write(reply.stdout)
    sys.stdout.flush()
    return reply.exit_status


if __name__ == "__main__":
    raise SystemExit(main())
