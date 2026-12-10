"""One call of DGX's ``serve.py gpu-slot`` as owner ``voices``, and its reply read strictly.

On the DGX Spark the host lends its GPU to one studio at a time. ``reserve`` asks for the slot under a grant before
any worker exists, ``reserve --worker-pid`` binds the one worker that may use it, ``release`` gives it back and
``status`` says who holds it and who waits behind it. The service runs ``/usr/bin/python3 -B <serve.py> gpu-slot ...
--json`` itself, as an argument vector with no shell, so the host can check that the command's parent is the service,
and reads the one line of JSON it prints.

A reply counts only when it has exactly the shape the contract fixes for that command, this owner and this grant.
Anything else is :class:`SlotUncertain`: no answer in time, a nonzero exit, output that is not one UTF-8 JSON object
or is too large, a reply for another grant or owner, a decision or code the command cannot give, a missing or extra
key. It never admits and never confirms a release, because the host may or may not have acted; the caller keeps its
grant recorded and asks again with the same grant. ``docs/spark-slot.md`` owns the contract.
"""

import json
import os
import re
import selectors
import subprocess
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal, TypeGuard, cast

Owner = Literal["local-image", "voices"]
WaitCode = Literal["gpu_in_use", "host_changing", "dgx_custody_unresolved"]
SlotState = Literal["vacant", "held", "busy", "unresolved"]
Operation = Literal["reserve", "bind", "release", "status"]

OWNER: Final = "voices"
PYTHON: Final = Path("/usr/bin/python3")
SERVE_PY: Final = Path("~/.local/share/dgx/runtime/serve.py")
TIMEOUT: Final = 5.0  # The host's own budget is 4 s per call, counted after its imports.
MAX_REPLY_BYTES: Final = 64 * 1024
GRANT: Final = re.compile(r"voices-[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
MAX_PID: Final = 2**31 - 1

_OWNERS: Final[dict[str, Owner]] = {"local-image": "local-image", "voices": "voices"}
_WAIT_CODES: Final[dict[str, WaitCode]] = {
    "gpu_in_use": "gpu_in_use",
    "host_changing": "host_changing",
    "dgx_custody_unresolved": "dgx_custody_unresolved",
}
_STATES: Final[dict[str, SlotState]] = {"vacant": "vacant", "held": "held", "busy": "busy", "unresolved": "unresolved"}
_COMMANDS: Final[dict[Operation, str]] = {
    "reserve": "reserve",
    "bind": "reserve --worker-pid",
    "release": "release",
    "status": "status",
}
_ERROR_CODES: Final = {1: "dgx_lane_error", 2: "invalid_arguments"}
_ERROR_KEYS: Final = frozenset(("decision", "code", "reason"))
_WAIT_KEYS: Final = frozenset(("decision", "owner", "grant", "code", "reason"))
_STATUS_KEYS: Final = frozenset(("decision", "state", "grant", "owner", "waiting_owners", "reason"))
_OLD_STATUS_KEYS: Final = frozenset(("decision", "state", "grant", "reason"))


@dataclass(frozen=True, slots=True)
class Admit:
    """The host admitted the grant (``reserve``), or bound the worker to it (``bind``)."""

    grant: str


@dataclass(frozen=True, slots=True)
class Wait:
    """Not now. ``code`` is one of the contract's three; ``reason`` is the host's text, to show and never to parse."""

    grant: str
    code: WaitCode
    reason: str


@dataclass(frozen=True, slots=True)
class Refuse:
    """The host refuses this request outright (``unsupported_request``); asking again does not change that."""

    grant: str
    reason: str


@dataclass(frozen=True, slots=True)
class Released:
    """The host confirms the grant is not held, whether or not it ever was. It says nothing about other services."""

    grant: str


@dataclass(frozen=True, slots=True)
class SlotStatus:
    """Who holds the slot as Voices sees it: ``held`` by Voices (with its ``grant``), ``busy`` (``owner`` names the
    other studio when one holds it), ``vacant`` or ``unresolved``; ``waiting_owners`` are studios waiting behind
    the holder, sorted."""

    state: SlotState
    grant: str | None
    owner: Owner | None
    waiting_owners: tuple[Owner, ...]
    reason: str


@dataclass(frozen=True, slots=True)
class SlotUncertain:
    """No answer the contract defines: the host may or may not have acted. Never an admit or a release.

    ``reason`` says what went wrong, with the host's own words when its error reply had the contract's shape;
    ``exit_status`` is the command's, when it ran to its end.
    """

    operation: Operation
    grant: str | None
    reason: str
    exit_status: int | None = None


@dataclass(frozen=True, slots=True)
class CommandResult:
    """What one run of a command gave: its exit status and stdout, or in ``failure`` why it gave neither."""

    exit_status: int | None
    stdout: bytes
    failure: str | None = None


Runner = Callable[[Sequence[str], float], CommandResult]


def run_command(argv: Sequence[str], timeout: float) -> CommandResult:
    """Run ``argv`` directly with stdin empty and stderr shared with this process; read at most
    ``MAX_REPLY_BYTES`` of stdout. A command that overruns either bound is killed and reaped before this returns."""
    deadline = time.monotonic() + timeout
    try:
        process = subprocess.Popen(list(argv), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, close_fds=True)
    except OSError as exc:
        return CommandResult(None, b"", f"could not be started ({exc.strerror or exc})")
    stream = process.stdout
    assert stream is not None
    try:
        stdout, failure = _read_bounded(stream.fileno(), deadline, timeout)
        if failure is None:
            try:
                return CommandResult(process.wait(timeout=max(0.0, deadline - time.monotonic())), stdout)
            except subprocess.TimeoutExpired:
                failure = f"did not exit within {timeout:g} s"
        return CommandResult(None, b"", failure)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        stream.close()


def _read_bounded(fd: int, deadline: float, timeout: float) -> tuple[bytes, str | None]:
    chunks: list[bytes] = []
    size = 0
    with selectors.DefaultSelector() as selector:
        selector.register(fd, selectors.EVENT_READ)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not selector.select(remaining):
                return b"", f"gave no answer within {timeout:g} s"
            chunk = os.read(fd, MAX_REPLY_BYTES + 1)
            if not chunk:
                return b"".join(chunks), None
            size += len(chunk)
            if size > MAX_REPLY_BYTES:
                return b"", f"printed more than {MAX_REPLY_BYTES} bytes"
            chunks.append(chunk)


class SlotCli:
    """DGX's ``gpu-slot`` command for owner ``voices``, one bounded call per method; ``run`` is the command seam."""

    def __init__(
        self, serve_py: Path = SERVE_PY, python: Path = PYTHON, *, timeout: float = TIMEOUT, run: Runner = run_command
    ) -> None:
        self.serve_py = serve_py.expanduser()
        self.python = python
        self.timeout = timeout
        self._run = run

    def reserve(self, grant: str) -> Admit | Wait | Refuse | SlotUncertain:
        """Ask for the slot under ``grant`` before any worker exists. The same grant asked again by the same
        service is the same request at the host, so an uncertain ask is repeated with it, never a new grant."""
        return self._ask("reserve", grant, ["--pid", str(os.getpid())])

    def bind(self, grant: str, worker_pid: int) -> Admit | Wait | Refuse | SlotUncertain:
        """Bind the worker, a direct child of this process leading its own process group, to the admitted grant."""
        if not 0 < worker_pid <= MAX_PID or worker_pid == os.getpid():
            raise ValueError(f"not a worker process id: {worker_pid}")
        return self._ask("bind", grant, ["--pid", str(os.getpid()), "--worker-pid", str(worker_pid)])

    def release(self, grant: str) -> Released | Wait | SlotUncertain:
        """Give the slot back for ``grant``; the host confirms a grant it does not hold just the same."""
        doc = self._call("release", grant, ["release", "--owner", OWNER, "--grant", _checked(grant), "--json"])
        if isinstance(doc, SlotUncertain):
            return doc
        if doc == {"decision": "released", "owner": OWNER, "grant": grant}:
            return Released(grant)
        answer = _wait(doc, grant)
        return answer if answer is not None else _outside("release", grant, doc)

    def status(self) -> SlotStatus | SlotUncertain:
        """Read who holds the slot and who waits, as Voices sees it. For display and stepping aside only."""
        doc = self._call("status", None, ["status", "--owner", OWNER, "--json"])
        if isinstance(doc, SlotUncertain):
            return doc
        answer = _status(doc)
        return answer if isinstance(answer, SlotStatus) else _uncertain("status", None, answer, 0)

    def _ask(self, operation: Operation, grant: str, pids: list[str]) -> Admit | Wait | Refuse | SlotUncertain:
        doc = self._call(operation, grant, ["reserve", "--owner", OWNER, "--grant", _checked(grant), *pids, "--json"])
        if isinstance(doc, SlotUncertain):
            return doc
        if doc == {"decision": "admit", "owner": OWNER, "grant": grant}:
            return Admit(grant)
        answer = _wait(doc, grant) or _refuse(doc, grant)
        return answer if answer is not None else _outside(operation, grant, doc)

    def _call(self, operation: Operation, grant: str | None, arguments: list[str]) -> dict[str, object] | SlotUncertain:
        if not self.serve_py.is_file():
            return _uncertain(operation, grant, f"was not run: {self.serve_py} is missing or not a file")
        result = self._run([str(self.python), "-B", str(self.serve_py), "gpu-slot", *arguments], self.timeout)
        if result.failure is not None:
            return _uncertain(operation, grant, result.failure)
        if result.exit_status != 0:
            detail = _error_reason(result)
            said = f"exited {result.exit_status}" + (f": {detail}" if detail is not None else "")
            return _uncertain(operation, grant, said, result.exit_status)
        doc = json_line(result.stdout)
        return doc if not isinstance(doc, str) else _uncertain(operation, grant, doc, 0)


def _checked(grant: str) -> str:
    if not GRANT.fullmatch(grant):
        raise ValueError(f"not a Voices grant id: {grant!r}")
    return grant


def _uncertain(operation: Operation, grant: str | None, what: str, exit_status: int | None = None) -> SlotUncertain:
    return SlotUncertain(operation, grant, f"DGX gpu-slot {_COMMANDS[operation]} {what}.", exit_status)


def _outside(operation: Operation, grant: str, doc: dict[str, object]) -> SlotUncertain:
    said = json.dumps(doc, ensure_ascii=False)
    return _uncertain(operation, grant, f"answered outside its contract: {said[:200]}", 0)


def _text(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and bool(value.strip())


def _identified(doc: dict[str, object], grant: str, decision: str) -> tuple[str, str] | None:
    """The code and reason of a five-key wait or refuse for this owner and grant."""
    if set(doc) != _WAIT_KEYS or doc["decision"] != decision or doc["owner"] != OWNER or doc["grant"] != grant:
        return None
    code, reason = doc["code"], doc["reason"]
    return (code, reason) if isinstance(code, str) and _text(reason) else None


def _wait(doc: dict[str, object], grant: str) -> Wait | None:
    said = _identified(doc, grant, "wait")
    return Wait(grant, _WAIT_CODES[said[0]], said[1]) if said is not None and said[0] in _WAIT_CODES else None


def _refuse(doc: dict[str, object], grant: str) -> Refuse | None:
    said = _identified(doc, grant, "refuse")
    return Refuse(grant, said[1]) if said is not None and said[0] == "unsupported_request" else None


def _status(doc: dict[str, object]) -> SlotStatus | str:
    if set(doc) == _OLD_STATUS_KEYS:
        return "answered without owner and waiting_owners, as a host before revision 3 does"
    if set(doc) != _STATUS_KEYS or doc["decision"] != "status":
        return "answered outside its contract"
    state, grant, owner, waiting, reason = (doc[key] for key in ("state", "grant", "owner", "waiting_owners", "reason"))
    if not isinstance(state, str) or state not in _STATES or not _text(reason):
        return "answered an unknown state or no reason"
    if _STATES[state] == "held":
        if not isinstance(grant, str) or not GRANT.fullmatch(grant) or owner != OWNER:
            return "said held without Voices' grant and owner"
        held = grant
    elif grant is not None:
        return "named a grant for a slot Voices does not hold"
    else:
        held = None
    if owner is not None and (not isinstance(owner, str) or owner not in _OWNERS):
        return "named an owner that is not a studio"
    holder = _OWNERS[owner] if isinstance(owner, str) else None
    if holder is not None and (state in ("vacant", "unresolved") or (state == "busy" and holder == OWNER)):
        return f"named {holder} as holder of a slot it calls {state}"
    if not isinstance(waiting, list):
        return "gave waiting_owners that are not a list"
    waiters: list[Owner] = []
    for item in cast("list[object]", waiting):
        if not isinstance(item, str) or item not in _OWNERS:
            return "named a waiting owner that is not a studio"
        waiters.append(_OWNERS[item])
    if waiters != sorted(set(waiters)) or (waiters and (holder is None or holder in waiters)):
        return "listed waiting owners out of order, twice, or with no other studio holding the slot"
    return SlotStatus(_STATES[state], held, holder, tuple(waiters), reason)


def _error_reason(result: CommandResult) -> str | None:
    """The host's reason, only from an error reply of the exact shape the contract gives that exit status."""
    expected = _ERROR_CODES.get(result.exit_status or 0)
    doc = json_line(result.stdout)
    if expected is None or isinstance(doc, str) or set(doc) != _ERROR_KEYS:
        return None
    reason = doc["reason"]
    return reason if doc["decision"] == "error" and doc["code"] == expected and _text(reason) else None


def json_line(data: bytes) -> dict[str, object] | str:
    """Read stdout as exactly one line holding one UTF-8 JSON object, or say why it is not one."""
    if len(data) > MAX_REPLY_BYTES:
        return f"printed more than {MAX_REPLY_BYTES} bytes"
    try:
        line = data.decode("utf-8").removesuffix("\n")
    except UnicodeDecodeError:
        return "printed bytes that are not UTF-8"
    if "\n" in line or not line.strip():
        return "did not print exactly one line"
    try:
        doc: object = json.loads(line, object_pairs_hook=_unique, parse_constant=_no_constant)
    except ValueError, RecursionError:
        return "printed a line that is not JSON, or repeats a key"
    if not isinstance(doc, dict):
        return "printed JSON that is not an object"
    return cast("dict[str, object]", doc)


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    doc = dict(pairs)
    if len(doc) != len(pairs):
        raise ValueError("a key appears twice")
    return doc


def _no_constant(name: str) -> object:
    raise ValueError(f"{name} is not JSON")
