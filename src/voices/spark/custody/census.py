"""Whether anything of a dead instance of the DGX Spark service is left in its place ``C``: the proof that lets one of
three callers, holding the service lock, release that instance's grant.

What is proved is the same for every caller: every process that could act for the dead instance is gone from ``C``.
Inside the unit (the stop-time settle in ``C/.control``, the next start in ``C/service``) the census reads ``C``'s own
members, then ``C/service``, then the caller's own branch, then every other branch, expected or not. The old
launcher's branch is proved empty before any worker branch is read, so nothing can move from it into a branch already
checked; the caller's own branch must hold the caller alone, with nothing below it. From outside (the operator's
settle), ``C`` reading recursively ``populated 0`` proves it, or ``C`` being absent: the kernel's ENOENT from a parent
opened on the cgroup2 mount. A permission error, another mount view or an unanswering manager is never absence. A
record that cannot be read whole proves nothing, and the grant is kept.
"""

from dataclasses import dataclass

from voices.spark.custody.seam import SERVICE, Absent, Kernel, Unreadable


@dataclass(frozen=True, slots=True)
class ProvedEmpty:
    """Nothing that could act for a dead instance remains in ``C``."""


@dataclass(frozen=True, slots=True)
class Survivors:
    """Processes remain in ``C``: each branch (``""`` for ``C`` itself) with the members read directly in it, which is
    empty when only a branch below it is populated."""

    found: tuple[tuple[str, tuple[int, ...]], ...]

    @property
    def reason(self) -> str:
        where = "; ".join(
            (f"C/{branch}" if branch else "C") + (f" (processes {', '.join(map(str, members))})" if members else "")
            for branch, members in self.found
        )
        return f"processes of the stopped service remain in its place: {where}"


Census = ProvedEmpty | Survivors | Unreadable


def census(kernel: Kernel, own: tuple[str, int] | None = None) -> Census:
    """Prove ``C`` holds nothing of a dead instance. ``own`` is the caller's branch and process id inside the unit
    (``(".control", pid)`` or ``("service", pid)``); None reads ``C`` from outside, with no exempt process in it."""
    unmounted = kernel.mounted()
    if unmounted is not None:
        return unmounted
    return _outside(kernel) if own is None else _inside(kernel, *own)


def _outside(kernel: Kernel) -> Census:
    populated = kernel.populated()
    if isinstance(populated, Absent) or populated is False:
        return ProvedEmpty()
    if isinstance(populated, Unreadable):
        return populated
    names = kernel.branches()
    found = [_found(kernel, name) for name in names] if isinstance(names, tuple) else []
    members = kernel.members()
    direct = [("", members)] if isinstance(members, tuple) and members else []
    return Survivors(tuple(direct + [entry for entry in found if entry is not None]) or (("", ()),))


def _inside(kernel: Kernel, own: str, pid: int) -> Census:
    members = kernel.members()
    if not isinstance(members, tuple):
        return _unread(kernel, members)
    found: list[tuple[str, tuple[int, ...]]] = [("", members)] if members else []
    names = kernel.branches()
    if not isinstance(names, tuple):
        return _unread(kernel, names)
    first = [SERVICE] if own == SERVICE else [SERVICE, own]
    for name in first + [name for name in names if name not in first]:
        answer = _own(kernel, name, pid) if name == own else _branch(kernel, name)
        if isinstance(answer, Unreadable):
            return answer
        found += answer
    return Survivors(tuple(found)) if found else ProvedEmpty()


def _branch(kernel: Kernel, name: str) -> list[tuple[str, tuple[int, ...]]] | Unreadable:
    """A branch other than the caller's: anything alive in it or below it survives."""
    populated = kernel.populated(name)
    if isinstance(populated, Unreadable):
        return populated
    if isinstance(populated, Absent) or not populated:
        return []
    # Never drop a positive population observation if a follow-up read races or fails.
    members = kernel.members(name)
    return [(name, members if isinstance(members, tuple) else ())]


def _own(kernel: Kernel, name: str, pid: int) -> list[tuple[str, tuple[int, ...]]] | Unreadable:
    """The caller's own branch: it holds the caller and no one else, and nothing lives below it."""
    members = kernel.members(name)
    if not isinstance(members, tuple):
        return _unread(kernel, members)
    if pid not in members:
        return Unreadable(f"{kernel.path(name)} does not hold this process ({pid}), which the kernel had in it")
    others = tuple(member for member in members if member != pid)
    found: list[tuple[str, tuple[int, ...]]] = [(name, others)] if others else []
    below = kernel.branches(name)
    if not isinstance(below, tuple):
        return _unread(kernel, below)
    for sub in below:
        answer = _branch(kernel, f"{name}/{sub}")
        if isinstance(answer, Unreadable):
            return answer
        found += answer
    return found


def _found(kernel: Kernel, name: str) -> tuple[str, tuple[int, ...]] | None:
    """A populated branch and its direct members as far as they read, for the operator; None when it is empty."""
    if kernel.populated(name) is not True:
        return None
    members = kernel.members(name)
    return name, members if isinstance(members, tuple) else ()


def _unread(kernel: Kernel, answer: Absent | Unreadable) -> Unreadable:
    """A record the caller is itself in cannot be missing: absence there proves nothing."""
    if isinstance(answer, Unreadable):
        return answer
    return Unreadable(f"{answer.path} is missing although the kernel has this process in {kernel.path()}")
