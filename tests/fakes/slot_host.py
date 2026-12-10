"""Drive the stand-in DGX host of ``fake_gpu_slot.py`` from a test: install it, change it, queue faults, read its log.

One host folder serves both ways of reaching it. :meth:`FakeSlotHost.run` answers a ``SlotCli`` in this process, so
lane tests stay fast; ``cli(subprocess=True)`` has the client run the installed script as the real ``python -B
serve.py`` child it runs on a Spark. Both read and change the same state, so a test can mix them.

Faults wait in one queue per operation (``reserve``, ``bind``, ``release``, ``status``); each call takes the next:
hang before or after the host's own effect (the second is a lost reply), any exit status with any output, any wait
or refusal, noise on stderr, or the four-key status of a host before revision 3. The handover notice can be written
at any moment between calls, or from ``after_call`` inside an in-process one, in every variant the host and the
lane must tell apart.
"""

import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fakes import fake_gpu_slot

from voices.spark.slot_cli import CommandResult, SlotCli

START = datetime(2026, 12, 10, 12, 0, tzinfo=UTC).timestamp()
NOTICE_REASON = "Release the GPU after this job for flash-next-tp2."
# The host's waits, today's and revision 3's, by what causes them; the reason text is display only.
WAIT_REASONS: dict[str, tuple[str, str]] = {
    "held_by_other": ("gpu_in_use", "GPU slot held by local-image grant local-image-1"),
    "foreign_gpu": ("gpu_in_use", "Foreign GPU compute processes are running"),
    "guarded_trial": ("gpu_in_use", "Spark B guarded trial is active"),
    "start_intent": ("host_changing", "A DGX start is in progress"),
    "lease_busy": ("host_changing", "DGX serving/product lane lease is busy"),
    "admission_lock": ("host_changing", "Voices DGX admission lock is busy"),
    "yielding": ("host_changing", "Spark B is yielding the shared LLM and embeddings for voices"),
    "restoring": ("host_changing", "Spark B is restoring the shared LLM and embeddings"),
    "claim_window": ("host_changing", "Spark B cooperative yield reserved for local-image claim window"),
    "handover": ("host_changing", f"Handover requested by pair-op-17: {NOTICE_REASON}"),
    "budget": ("host_changing", "GPU slot probe budget expired; retry shortly"),
    "custody": ("dgx_custody_unresolved", "Legacy Voices DGX custody is unresolved"),
    "gpu_context": ("dgx_custody_unresolved", f"Voices worker PID 4242 {fake_gpu_slot.CONTEXT_BEFORE_BIND}"),
}
Fault = dict[str, Any]


def hang(*, after_effect: bool = False) -> Fault:
    """Never answer, before the host acts or after it (a lost reply); the client times out."""
    return {"kind": "hang", "after_effect": after_effect}


def output(stdout: bytes | str, *, status: int = 0, after_effect: bool = False) -> Fault:
    """Print exactly ``stdout`` and exit with ``status``, before the host acts or after it."""
    data = stdout.encode() if isinstance(stdout, str) else stdout
    return {"kind": "output", "status": status, "stdout": data.hex(), "after_effect": after_effect}


def error(status: int, code: str, reason: str, *, after_effect: bool = False) -> Fault:
    """An error reply in the contract's shape: exit 1 ``dgx_lane_error``, exit 2 ``invalid_arguments``."""
    doc = {"decision": "error", "code": code, "reason": reason}
    return output(json.dumps(doc) + "\n", status=status, after_effect=after_effect)


def wait(code: str, reason: str) -> Fault:
    """Answer wait with this code and reason; the host changes nothing."""
    return {"kind": "wait", "code": code, "reason": reason}


def refuse(reason: str = "Unsupported request") -> Fault:
    return {"kind": "refuse", "reason": reason}


def noisy_stderr(noise: bytes = b"diagnostic \xff\xfe not UTF-8\n") -> Fault:
    """Answer as usual, with these bytes on stderr."""
    return {"kind": "stderr", "stderr": noise.hex()}


def four_key_status() -> Fault:
    """Answer status without ``owner`` and ``waiting_owners``, as a host before revision 3 would."""
    return {"kind": "four_key"}


def dead_pid() -> int:
    """The id of a process that has exited and been reaped."""
    child = subprocess.Popen([sys.executable, "-c", ""])
    child.wait()
    return child.pid


class FakeSlotHost:
    """The stand-in host under ``home``: state in ``<home>/.local/state/dgx``, script at ``serve_py``."""

    def __init__(self, home: Path, *, now: float = START) -> None:
        self.directory = home / ".local/state/dgx"
        self.serve_py = home / ".local/share/dgx/runtime/serve.py"
        self.notice = self.directory / fake_gpu_slot.NOTICE
        for folder in (self.directory, self.serve_py.parent):
            folder.mkdir(parents=True, mode=0o700)
            folder.chmod(0o700)
        shutil.copyfile(fake_gpu_slot.__file__, self.serve_py)
        (self.directory / fake_gpu_slot.STATE).write_text(json.dumps(fake_gpu_slot.initial_state(now)))
        # Runs after each in-process call with its log entry, before the client reads the reply: the moment to
        # publish a notice just after a bind's admit, or to change the host between two calls of one step.
        self.after_call: Callable[[dict[str, Any]], None] | None = None

    def cli(self, *, subprocess: bool = False, timeout: float = 5.0) -> SlotCli:
        """A client of this host: in this process, or running the installed script as a real child."""
        python = Path(sys.executable)
        if subprocess:
            return SlotCli(self.serve_py, python, timeout=timeout)
        return SlotCli(self.serve_py, python, timeout=timeout, run=self.run)

    def run(self, argv: Sequence[str], timeout: float) -> CommandResult:
        """The command seam: answer ``argv`` as the installed script would, with this process as the caller."""
        words = list(argv)
        script = words.index(str(self.serve_py))
        reply = fake_gpu_slot.handle(self.directory, words[script + 1 :], parent=os.getpid(), options=words[1:script])
        if self.after_call is not None:
            self.after_call(self.calls()[-1])
        if reply.hang:
            return CommandResult(None, b"", f"gave no answer within {timeout:g} s")
        return CommandResult(reply.exit_status, reply.stdout)

    # The host's state and clock.

    @property
    def state(self) -> dict[str, Any]:
        return json.loads((self.directory / fake_gpu_slot.STATE).read_text())

    @property
    def now(self) -> float:
        return self.state["now"]

    @property
    def slot(self) -> dict[str, Any] | None:
        return self.state["slot"]

    @property
    def acquired(self) -> list[dict[str, Any]]:
        """Each new acquisition of the slot; a same-grant repeat adds none."""
        return self.state["acquired"]

    @property
    def released(self) -> list[dict[str, Any]]:
        """Each ``released`` answer with what the host did: acknowledged, passed_through, kept_yielded, returned."""
        return self.state["released"]

    def calls(self) -> list[dict[str, Any]]:
        """Every call in order: host time, operation, args, interpreter options, parent, overlap, fault, reply."""
        log = self.directory / fake_gpu_slot.LOG
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def change(self, **fields: Any) -> None:
        """Set ``revision`` (3, or 2 for the older host), ``posture`` (``vacant`` or ``standing``), ``intent``,
        ``unresolved`` or ``gpu_pids`` (processes holding a GPU context)."""
        with fake_gpu_slot.edit(self.directory) as (state, _):
            unknown = set(fields) - {"revision", "posture", "intent", "unresolved", "gpu_pids"}
            assert not unknown, unknown
            state.update(fields)

    def advance(self, seconds: float) -> float:
        with fake_gpu_slot.edit(self.directory) as (state, _):
            state["now"] += seconds
            return state["now"]

    def inject(self, operation: str, *faults: Fault) -> None:
        """Queue faults for the next calls of ``reserve``, ``bind``, ``release`` or ``status``, one per call."""
        assert operation in ("reserve", "bind", "release", "status"), operation
        with fake_gpu_slot.edit(self.directory) as (state, _):
            state["faults"].setdefault(operation, []).extend(faults)

    def claim(self, owner: str = "local-image", grant: str = "local-image-1", *, server: int | None = None) -> None:
        """Make ``owner``'s studio (process ``server``, this one by default) hold the slot, as its admit would."""
        with fake_gpu_slot.edit(self.directory) as (state, _):
            state["waiters"].pop(owner, None)
            server = os.getpid() if server is None else server
            slot = {"owner": owner, "grant": grant, "server": server, "worker": None, "boot": state["boot"]}
            state["slot"] = slot | {"before": [], "bound": False}
            state["acquired"].append({"owner": owner, "grant": grant, "at": state["now"]})

    def vacate(self) -> None:
        """The holder gives the slot back outside this test's client."""
        with fake_gpu_slot.edit(self.directory) as (state, _):
            state["slot"] = None

    def stamp_waiter(self, owner: str = "local-image", *, age: float = 0.0) -> None:
        """Record ``owner`` waiting behind the holder, ``age`` seconds ago, as its reserve would."""
        with fake_gpu_slot.edit(self.directory) as (state, _):
            state["waiters"][owner] = state["now"] - age

    def reboot(self) -> None:
        """A new boot: a held slot is now from an earlier boot, waiters are gone."""
        with fake_gpu_slot.edit(self.directory) as (state, _):
            state["boot"] = f"boot-{int(state['boot'].removeprefix('boot-')) + 1}"
            state["waiters"] = {}

    def publish_notice(
        self,
        grant: str,
        *,
        age: float = 0.0,
        reason: str = NOTICE_REASON,
        requested_by: str = "pair-op-17",
        raw: bytes | None = None,
        mode: int = 0o600,
        symlink: bool = False,
    ) -> None:
        """Write the handover notice as DGX does (whole, flushed, then renamed into place), ``age`` seconds old by
        the host's clock (negative is future-dated); ``raw``, ``mode`` or ``symlink`` make the variants the host
        refuses. A ``reason`` past 64 KiB makes it too large."""
        doc = {"grant": grant, "requested_by": requested_by, "requested_at": self.now - age, "reason": reason}
        data = raw if raw is not None else json.dumps(doc).encode()
        written = self.directory / ("notice-target.json" if symlink else ".gpu-slot-handover.json.new")
        fd = os.open(written, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
        try:
            os.fchmod(fd, mode)
            os.write(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        if symlink:
            link = self.directory / ".gpu-slot-handover.link"
            link.symlink_to(written)
            written = link
        os.replace(written, self.notice)

    def withdraw_notice(self) -> None:
        self.notice.unlink(missing_ok=True)
