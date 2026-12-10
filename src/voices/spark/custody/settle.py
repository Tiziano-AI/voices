"""The dead-instance proof on the DGX Spark: settling the grant a stopped or crashed service left, from each of its
three callers, and the two states a stopped service is in.

The proof is the census (:mod:`voices.spark.custody.census`) under the service lock. The callers differ in how they
establish that they look at ``C``, and in the order they act:

- **The stop-time settle** (``voices service settle --after-stop``, the unit's ``ExecStopPost``) authenticates as the
  unit's control process in ``C/.control``; writes ``cgroup.kill`` into ``C/service`` and every other branch but its
  own; only then takes the lock, which a live worker still held; proves the census with ``.control`` holding itself
  alone; releases exactly the recorded grant and removes the record. It alone kills. It never raises, so systemd sees
  it end well, and its answer says what it could not prove.
- **The next start** authenticates as the unit's main process, alone in ``C/service``, before it starts any helper;
  then takes the lock and proves the census, never killing. Anything but :class:`Started` means: do not serve.
- **The operator's settle** (``voices service settle``) is refused while the service runs, since it holds the lock;
  then it reads ``C`` from outside, never killing.

A record from an earlier boot skips the census: its processes cannot be alive. A release is retried every quarter
second within the caller's budget. The host's ``released`` for exactly ``G`` is the acknowledgement; from then on only
local clean-up is retried. Whoever obtains it notes the release time beside the record. Nothing promises a release
ever happens, so a stopped service is in one of two :class:`Stopped` states.
"""

import os
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Final

from voices.domain.errors import VoicesError
from voices.spark.custody.census import ProvedEmpty, census
from voices.spark.custody.grant_store import GrantStore, LastSettle, last_settle
from voices.spark.custody.seam import CONTROL, SERVICE, Kernel, Unreadable
from voices.spark.custody.systemd import Facts, UnitFacts, check_service_place, check_stop_post_place, unit_facts
from voices.spark.grant import GrantRecord, ServiceLock, SparkState, peek, spark_missing
from voices.spark.slot_cli import Released, SlotCli, SlotStatus, SlotUncertain, Wait

SETTLE_EVERY: Final = 0.25
RECOVER: Final = "`voices service settle`, or a start of the service"
PENDING_REASON: Final = "a release was sent to the DGX host and has not yet been confirmed"
_HELD: Final = (
    "The service lock is held: the service is running, or a process it left still is. Stop it with `voices service "
    "stop`; its stop-time settle gives the GPU back."
)

Clock = Callable[[], float]
Sleep = Callable[[float], None]


@dataclass(frozen=True, slots=True)
class Settled:
    """Nothing of the dead instance holds a grant: ``grant`` was acknowledged released, or none was recorded (None).
    ``cleanup`` says what local clean-up after the acknowledgement did not finish; the next settle retries it."""

    grant: str | None
    cleanup: str | None = None


@dataclass(frozen=True, slots=True)
class Kept:
    """The grant stays recorded, and may still be held: ``reason`` is what was not proved, or what the host answered.
    ``grant`` is None when the record itself cannot be read. ``error`` is the state or record error behind it, when
    one is, so a start can tell state no restart cures from state it could not use for now."""

    grant: str | None
    reason: str
    error: Exception | None = field(default=None, compare=False)


@dataclass(frozen=True, slots=True)
class Refused:
    """This caller could not establish ``C``, or the service runs: nothing was killed, proved or released."""

    reason: str


@dataclass(frozen=True, slots=True)
class Started:
    """The next start may serve: it holds the service lock, and nothing of an earlier instance holds a grant."""

    lock: ServiceLock
    settled: Settled


def settle_after_stop(
    kernel: Kernel,
    state: SparkState,
    cli: SlotCli,
    *,
    within: float,
    environ: Mapping[str, str] = os.environ,
    facts: Facts = unit_facts,
    clock: Clock = time.monotonic,
    sleep: Sleep = time.sleep,
) -> Settled | Kept | Refused:
    """The stop-time settle, within ``within`` seconds from entry; never raises."""
    try:
        deadline = clock() + within
        checked = check_stop_post_place(kernel, environ=environ, facts=_bound_facts(facts, deadline, clock))
        if isinstance(checked, Unreadable):
            return Kept(_recorded_grant(state), checked.reason)
        if checked is not None:
            return Refused(checked)
        if spark_missing(state):
            return Settled(None)  # Verified ENOENT: no service kept state here, so none recorded a grant.
        if clock() > deadline:
            return Kept(_recorded_grant(state), _host_said(None))
        lock = _kill_until_locked(kernel, state, deadline, clock, sleep)
        if lock is None:
            reason = "a process of the stopped service still holds its lock after every branch of its place was killed"
            return Kept(_recorded_grant(state), reason)
        try:
            own = (CONTROL, os.getpid())
            return _settle(kernel, GrantStore(state, lock), cli, deadline, own, kill=True, clock=clock, sleep=sleep)
        finally:
            lock.close()
    except Exception as error:
        return Kept(_recorded_grant(state), f"the settle after the stop failed: {error}")


def settle_at_start(
    kernel: Kernel,
    state: SparkState,
    cli: SlotCli,
    *,
    within: float,
    environ: Mapping[str, str] = os.environ,
    facts: Facts = unit_facts,
    clock: Clock = time.monotonic,
    sleep: Sleep = time.sleep,
) -> Started | Kept | Refused:
    """The next start's settle, before it serves: on anything but :class:`Started`, exit non-zero without serving."""
    deadline = clock() + within
    checked = check_service_place(kernel, environ=environ, facts=_bound_facts(facts, deadline, clock))
    if isinstance(checked, Unreadable):
        return Kept(None, checked.reason)
    if checked is not None:
        return Refused(checked)
    try:
        state.prepare()
        lock = ServiceLock.try_take(state)
    except (VoicesError, OSError) as error:
        return Kept(None, str(error), error)
    if lock is None:
        return Kept(_recorded_grant(state), "a process of an earlier start of the service still holds its lock")
    try:
        store, own = GrantStore(state, lock), (SERVICE, os.getpid())
        outcome = _settle(kernel, store, cli, deadline, own, kill=False, require_census=True, clock=clock, sleep=sleep)
    except (VoicesError, OSError) as error:
        outcome = Kept(_recorded_grant(state), str(error), error)
    except BaseException:
        lock.close()
        raise
    if isinstance(outcome, Settled) and outcome.cleanup is None:
        return Started(lock, outcome)
    lock.close()
    if isinstance(outcome, Settled):
        return Kept(outcome.grant, outcome.cleanup or "local cleanup after release did not finish")
    return outcome


def settle_by_operator(
    kernel: Kernel,
    state: SparkState,
    cli: SlotCli,
    *,
    within: float,
    clock: Clock = time.monotonic,
    sleep: Sleep = time.sleep,
) -> Settled | Kept | Refused:
    """``voices service settle`` from outside the unit, within ``within`` seconds."""
    deadline = clock() + within
    try:
        if spark_missing(state):
            return Settled(None)
        lock = ServiceLock.try_take(state)
    except (VoicesError, OSError) as error:
        return Kept(None, str(error))
    if lock is None:
        return Refused(_HELD)
    try:
        store = GrantStore(state, lock)
        return _settle(kernel, store, cli, deadline, None, kill=False, clock=clock, sleep=sleep)
    except (VoicesError, OSError) as error:
        return Kept(_recorded_grant(state), str(error))
    finally:
        lock.close()


@dataclass(frozen=True, slots=True)
class Stopped:
    """A stopped service's grant: given back (``grant`` names a record left behind, if any), or kept with ``grant``,
    what was not proved or what the host answered, and the command that recovers it."""

    given_back: bool
    grant: str | None = None
    reason: str | None = None

    def describe(self) -> str:
        if self.given_back:
            if self.grant is None:
                return "stopped, GPU given back"
            return f"stopped, GPU given back; the record of {self.grant} was left behind, and {RECOVER} removes it"
        why = self.reason or "no settle has said why yet"
        return f"stopped, grant kept: {self.grant}, because {why}. Recover it with {RECOVER}."


def stopped(record: GrantRecord | None, last: LastSettle | None) -> Stopped:
    """Which of the two states a stopped service is in, from its grant record and the last settle note."""
    if record is None:
        return Stopped(True)
    noted = last if last is not None and last.grant == record.grant else None
    if noted is not None and noted.released:
        return Stopped(True, record.grant)
    why = None if noted is None else (noted.reason or (PENDING_REASON if noted.pending else None))
    return Stopped(False, record.grant, why)


def _settle(
    kernel: Kernel,
    store: GrantStore,
    cli: SlotCli,
    deadline: float,
    own: tuple[str, int] | None,
    *,
    kill: bool,
    require_census: bool = False,
    clock: Clock,
    sleep: Sleep,
) -> Settled | Kept:
    """Under the lock: prove the census, persist release-pending before sending, and reconcile a pending release
    read-only by grant ID before ever sending another release."""
    record = store.recorded()
    if record is None:
        if require_census:
            answer = census(kernel, own)
            if not isinstance(answer, ProvedEmpty):
                return Kept(None, answer.reason)
        return Settled(None)
    note = last_settle(store.state)
    mine = note if note is not None and note.grant == record.grant else None
    if mine is not None and mine.released:
        if require_census:
            answer = census(kernel, own)
            if not isinstance(answer, ProvedEmpty):
                return Kept(record.grant, answer.reason)
        return _remove_record(store, record)
    pending = mine is not None and mine.pending
    if pending:
        reconciled = _reconcile_pending(
            kernel, store, cli, record, deadline, own, require_census=require_census, clock=clock, sleep=sleep
        )
        if reconciled is not None:
            return reconciled
    boot = kernel.boot_id()
    if isinstance(boot, Unreadable) or boot == record.boot_id:  # Only a boot proved earlier skips the census.
        answer = census(kernel, own)
        while kill and not isinstance(answer, ProvedEmpty) and clock() + SETTLE_EVERY <= deadline:
            _kill_branches(kernel)
            sleep(SETTLE_EVERY)
            answer = census(kernel, own)
        if not isinstance(answer, ProvedEmpty):
            return _kept(kernel, store, record, answer.reason, pending=pending)
    return _release(
        kernel, store, cli, record, deadline, own, require_census=require_census, already_pending=pending,
        clock=clock, sleep=sleep,
    )  # fmt: skip


def _reconcile_pending(
    kernel: Kernel,
    store: GrantStore,
    cli: SlotCli,
    record: GrantRecord,
    deadline: float,
    own: tuple[str, int] | None,
    *,
    require_census: bool,
    clock: Clock,
    sleep: Sleep,
    fallback: str | None = None,
) -> Settled | Kept | None:
    """Reconcile a pending release read-only via ``cli.status()``; return None only when the host positively proves
    ``record.grant`` is still held."""
    status: SlotStatus | SlotUncertain | None = None
    while True:
        pause = 0.0 if status is None else SETTLE_EVERY
        if clock() + pause + cli.timeout > deadline:
            reason = _status_unresolved(record.grant, status, fallback=fallback)
            return _kept(kernel, store, record, reason, pending=True)
        if pause:
            sleep(pause)
        status = cli.status()
        if isinstance(status, SlotStatus):
            if status.state == "held" and status.grant == record.grant:
                return None
            if status.state in ("vacant", "busy", "held"):
                if require_census:
                    answer = census(kernel, own)
                    if not isinstance(answer, ProvedEmpty):
                        return _kept(kernel, store, record, answer.reason, pending=True)
                return _finish_release(kernel, store, record)


def _release(
    kernel: Kernel,
    store: GrantStore,
    cli: SlotCli,
    record: GrantRecord,
    deadline: float,
    own: tuple[str, int] | None,
    *,
    require_census: bool,
    already_pending: bool,
    clock: Clock,
    sleep: Sleep,
) -> Settled | Kept:
    """Durably flush release-pending before sending; ask only when the answer can arrive within ``deadline``."""
    if clock() + cli.timeout > deadline:
        return _kept(kernel, store, record, _host_said(None), pending=already_pending)
    noted = _note(kernel, store, record.grant, released=False, reason=PENDING_REASON, pending=True)
    if noted is not None:
        return Kept(record.grant, noted)
    answer: Released | Wait | SlotUncertain | None = None
    while not isinstance(answer, Released):
        pause = 0.0 if answer is None else SETTLE_EVERY
        if clock() + pause + cli.timeout > deadline:
            return _kept(kernel, store, record, _host_said(answer), pending=True)
        if pause:
            sleep(pause)
        answer = cli.release(record.grant)
        if isinstance(answer, SlotUncertain):
            reconciled = _reconcile_pending(
                kernel, store, cli, record, deadline, own, require_census=require_census,
                clock=clock, sleep=sleep, fallback=answer.reason,
            )  # fmt: skip
            if reconciled is not None:
                return reconciled
    return _finish_release(kernel, store, record)


def _finish_release(kernel: Kernel, store: GrantStore, record: GrantRecord) -> Settled:
    noted = _note(kernel, store, record.grant, released=True)
    if noted is not None:  # Keep the record and its pending note until the release time is durably persisted.
        return Settled(record.grant, noted)
    return _remove_record(store, record)


def _remove_record(store: GrantStore, record: GrantRecord) -> Settled:
    try:
        store.remove(record)
    except (VoicesError, OSError) as error:
        return Settled(record.grant, f"its record could not be removed: {error}")
    return Settled(record.grant)


def _kill_until_locked(
    kernel: Kernel, state: SparkState, deadline: float, clock: Clock, sleep: Sleep
) -> ServiceLock | None:
    """Kill every branch but ``.control``, then try the lock; again every quarter second until ``deadline``."""
    while True:
        _kill_branches(kernel)
        lock = ServiceLock.try_take(state)
        if lock is not None or clock() + SETTLE_EVERY > deadline:
            return lock
        sleep(SETTLE_EVERY)


def _kill_branches(kernel: Kernel) -> None:
    """``cgroup.kill`` into ``C/service`` and every other branch of ``C`` but ``.control``, where this runs."""
    names = kernel.branches()
    others = [name for name in names if name not in (SERVICE, CONTROL)] if isinstance(names, tuple) else []
    for name in (SERVICE, *others):
        kernel.kill(name)


def _kept(kernel: Kernel, store: GrantStore, record: GrantRecord, reason: str, *, pending: bool = False) -> Kept:
    _note(kernel, store, record.grant, released=False, reason=reason, pending=pending)
    return Kept(record.grant, reason)


def _note(
    kernel: Kernel,
    store: GrantStore,
    grant: str,
    *,
    released: bool,
    reason: str | None = None,
    pending: bool = False,
) -> str | None:
    """Note the settle beside the record; what kept it from being noted, or None."""
    boot = kernel.boot_id()
    if isinstance(boot, Unreadable):
        return f"the settle could not be noted: {boot.reason}"
    try:
        store.note(LastSettle(grant, released, reason, boot, kernel.boottime(), pending=pending))
    except (VoicesError, OSError) as error:
        return f"the settle could not be noted: {error}"
    return None


def _status_unresolved(grant: str, status: SlotStatus | SlotUncertain | None, *, fallback: str | None = None) -> str:
    if status is None:
        return fallback or "too little of the settle's time was left to ask the DGX host"
    if isinstance(status, SlotUncertain):
        return f"{fallback} ({status.reason})" if fallback else status.reason
    return f"the DGX host could not establish whether {grant} is still held ({status.state}): {status.reason}"


def _host_said(answer: Wait | SlotUncertain | None) -> str:
    if answer is None:
        return "too little of the settle's time was left to ask the DGX host"
    if isinstance(answer, Wait):
        return f"the DGX host answered wait ({answer.code}): {answer.reason}"
    return answer.reason


def _bound_facts(facts: Facts, deadline: float, clock: Clock) -> Facts:
    """Bound the real ``systemctl`` lookup by the remaining settle budget; custom test fakes run as supplied."""
    if facts is not unit_facts:
        return facts

    def bounded() -> UnitFacts | Unreadable:
        left = deadline - clock()
        if left <= 0:
            return Unreadable("too little of the settle's time was left to ask systemd")
        return unit_facts(timeout=left)

    return bounded


def _recorded_grant(state: SparkState) -> str | None:
    """The recorded grant, for naming it when the settle could not finish; None when it cannot be read."""
    try:
        record = peek(state)
    except VoicesError, OSError:
        return None
    return None if record is None else record.grant
