"""The DGX Spark service's two exchanges with its systemd user manager: telling it what the service is doing
(``NOTIFY_SOCKET``), and proving from where a caller runs.

``voices serve`` serves only as ``voices.service``'s main process, alone in ``C/service``. ``voices service settle
--after-stop`` acts only as that unit's stop-time command in ``C/.control``. Each is proved by three witnesses
together: the kernel's record of the caller's cgroup, the exec id and invocation id systemd put in its environment,
and the manager's own answer naming it. A flag, an environment variable or a cgroup name alone is never authority.
The kernel is read before ``systemctl`` (a helper) is started, so a caller found alone in its branch was alone before
it added anyone.
"""

import os
import socket
from collections.abc import Callable, Mapping, MutableMapping
from dataclasses import dataclass
from functools import partial
from typing import Final

from voices.spark import systemctl
from voices.spark.custody.seam import CONTROL, SERVICE, UNIT, Kernel, Unreadable
from voices.spark.systemctl import Systemctl

_INVOCATION: Final = "INVOCATION_ID"
_EXEC_PID: Final = "SYSTEMD_EXEC_PID"
_SHOWN: Final = ("MainPID", "ControlPID", "InvocationID")


def notify_address(value: str) -> str:
    """The socket address ``NOTIFY_SOCKET`` names: an absolute path, or ``@name`` in Linux's abstract namespace."""
    if value.startswith("@") and len(value) > 1:
        return "\0" + value[1:]
    if value.startswith("/"):
        return value
    raise ValueError(f"NOTIFY_SOCKET names no socket systemd listens on: {value!r}")


def notify(state: str, environ: Mapping[str, str] = os.environ) -> bool:
    """Send one notification (``READY=1``, ``WATCHDOG=1``, ``STATUS=...``) to the manager as one datagram. False when
    systemd did not start this process (no ``NOTIFY_SOCKET``); OSError when it cannot be sent."""
    value = environ.get("NOTIFY_SOCKET")
    if not value:
        return False
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
        sock.sendto(state.encode(), notify_address(value))
    return True


def take_notify(environ: MutableMapping[str, str] = os.environ) -> Callable[[str], bool]:
    """Take ``NOTIFY_SOCKET`` out of the environment, so no helper or worker inherits it, and return :func:`notify`
    bound to it: the one way the service speaks to its manager from then on."""
    return partial(notify, environ={"NOTIFY_SOCKET": environ.pop("NOTIFY_SOCKET", "")})


@dataclass(frozen=True, slots=True)
class UnitFacts:
    """What the user manager says of ``voices.service`` now: its main and control process (None when it has none)
    and the id of its current invocation."""

    main_pid: int | None
    control_pid: int | None
    invocation: str


Facts = Callable[[], "UnitFacts | Unreadable"]


def unit_facts(run: Systemctl | None = None, *, timeout: float | None = None) -> UnitFacts | Unreadable:
    """Ask the user manager for the unit's main and control process and its invocation id; ``run`` is the seam
    (``systemctl.run_systemctl`` by default, as for :class:`~voices.spark.systemctl.UserUnit`)."""
    args = ["show", UNIT, f"--property={','.join(_SHOWN)}"]
    if run is not None:
        ran = run(args)
    elif timeout is not None:
        ran = systemctl.run_within(args, timeout)
    else:
        ran = systemctl.run_systemctl(args)
    if ran.status != 0:
        return Unreadable(f"systemd cannot be asked about {UNIT}: {ran.err or 'no reason given'}")
    shown = {key: value for key, _, value in (line.partition("=") for line in ran.out.splitlines())}
    if set(shown) != set(_SHOWN) or not all(shown[key].isdigit() for key in _SHOWN[:2]):
        return Unreadable(f"systemd answered about {UNIT} in a form Voices does not read")
    return UnitFacts(int(shown["MainPID"]) or None, int(shown["ControlPID"]) or None, shown["InvocationID"])


def check_service_place(
    kernel: Kernel, *, environ: Mapping[str, str] = os.environ, facts: Facts = unit_facts, pid: int | None = None
) -> str | Unreadable | None:
    """Why this process may not serve, :class:`Unreadable` when kernel/manager evidence is transiently unreadable,
    or None: it must be in ``C/service`` by the kernel's record and its only member, named by systemd's exec and
    invocation ids, and be the manager's main process of that invocation. Call it before starting any helper."""
    me = os.getpid() if pid is None else pid
    placed = _placed(kernel, SERVICE, me, environ, alone=True)
    if isinstance(placed, Unreadable):
        return placed
    why = placed
    if why is None:
        answer = facts()
        if isinstance(answer, Unreadable):
            return answer
        if answer.main_pid != me or answer.invocation != environ[_INVOCATION]:
            why = f"systemd names process {answer.main_pid} of invocation {answer.invocation or 'none'} as its main"
    if why is None:
        return None
    return (
        f"`voices serve` runs on the DGX Spark only as {UNIT}'s main process, alone in {kernel.path(SERVICE)}, and "
        f"here {why}. Start the service with `voices service start`."
    )


def check_stop_post_place(
    kernel: Kernel, *, environ: Mapping[str, str] = os.environ, facts: Facts = unit_facts, pid: int | None = None
) -> str | Unreadable | None:
    """Why this process may not act as the unit's stop-time command, :class:`Unreadable` when kernel/manager evidence
    is transiently unreadable, or None: it must be in ``C/.control`` by the kernel's record, named by systemd's exec
    and invocation ids, and be the manager's control process of that invocation. Only then may it kill what is left."""
    me = os.getpid() if pid is None else pid
    placed = _placed(kernel, CONTROL, me, environ, alone=False)
    if isinstance(placed, Unreadable):
        return placed
    why = placed
    if why is None:
        answer = facts()
        if isinstance(answer, Unreadable):
            return answer
        if answer.control_pid != me or answer.invocation != environ[_INVOCATION]:
            why = f"systemd names process {answer.control_pid} of invocation {answer.invocation or 'none'} as its own"
    if why is None:
        return None
    return (
        f"`voices service settle --after-stop` acts only as {UNIT}'s stop-time command in {kernel.path(CONTROL)}, "
        f"and here {why}. To settle by hand, run `voices service settle`."
    )


def _placed(
    kernel: Kernel, branch: str, pid: int, environ: Mapping[str, str], *, alone: bool
) -> str | Unreadable | None:
    """What the kernel and the environment say against ``pid`` running in ``C/branch`` as systemd started it."""
    unmounted = kernel.mounted()
    if unmounted is not None:
        return unmounted if unmounted.transient else unmounted.reason
    where = kernel.cgroup_of()
    if isinstance(where, Unreadable):
        return where if where.transient else where.reason
    if where != kernel.path(branch):
        return f"the kernel has it in {where}"
    if alone:
        members = kernel.members(branch)
        if not isinstance(members, tuple):
            if isinstance(members, Unreadable):
                return members if members.transient else members.reason
            return f"{members.path} is missing"
        if members != (pid,):
            return f"{kernel.path(branch)} holds processes {', '.join(map(str, members)) or 'none'}, not it alone"
    if environ.get(_EXEC_PID) != str(pid) or not environ.get(_INVOCATION):
        return f"systemd's exec and invocation ids do not name it (process {pid})"
    return None
