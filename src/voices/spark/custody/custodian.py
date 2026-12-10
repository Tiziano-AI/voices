"""The living DGX Spark service's custodian: the one thread that ends a worker, proves, releases, reaps and removes.

Each pass looks at the held grant. With no drain, it watches for a worker that exited by itself (a ``now`` drain, so
the next job gets a fresh one) and latches the quiet period's drain once it is over. With a drain, it ends the worker
when the drain's urgency says (:meth:`~voices.spark.custody.launch.Launch.end`, again every ``kill_every`` seconds),
then, holding the slot mutex, takes the last look at custody and the live proof
(:meth:`~voices.spark.custody.launch.Launch.proved`, whose ``none`` case is the workerless grant) and only on it
releases exactly that grant. Nothing but the proof authorises a release; while it does not hold, the grant stays and
custody says why. Once the host acknowledges, only local clean-up remains, each step retried until done: the settle
note (:class:`~voices.spark.custody.grant_store.LastSettle`, the hold-off's anchor across restarts), reaping the
leader, removing the record, retiring the empty cgroup. Then custody holds nothing, and a new grant may follow.

The custodian pings systemd's watchdog only after a completed pass, only once the service said it is ready, and only
while the sentinel's last completed read of the notice is recent: a stuck custodian or a stale sentinel goes silent.
"""

import threading
from collections.abc import Callable
from contextlib import suppress
from typing import Final

from voices.domain.errors import GrantRecordError, VoicesError
from voices.spark.custody import systemd
from voices.spark.custody.custody import Custody, Drain, Held
from voices.spark.custody.grant_store import GrantStore, LastSettle
from voices.spark.custody.launch import Exited, Leader, NotProved
from voices.spark.custody.seam import Exit, Kernel, Unreadable, die
from voices.spark.custody.settle import PENDING_REASON
from voices.spark.slot_cli import Released, SlotCli, SlotStatus, SlotUncertain, Wait

EXITED: Final = "The speech engine stopped by itself, so Voices gives its GPU back and starts a new one."
_NEVER: Final = float("-inf")

Notify = Callable[[str], bool]


class Custodian:
    """Ends workers and settles grants for ``custody``; see the module text."""

    def __init__(
        self,
        custody: Custody,
        store: GrantStore,
        cli: SlotCli,
        kernel: Kernel,
        *,
        notify: Notify = systemd.notify,
        exit: Exit = die,
    ) -> None:
        self._custody = custody
        self._store = store
        self._cli = cli
        self._kernel = kernel
        self._notify = notify
        self._exit = exit
        self._ready = threading.Event()
        self._next_try = _NEVER  # When the next release, or the next attempt at clean-up, may go.
        self._noted = self._reaped = self._removed = False  # The acknowledged grant's clean-up so far.
        self._pending_grant: str | None = None  # Grant whose release-pending note is already on disk.
        self._reconcile_grant: str | None = None  # Grant whose last release was uncertain: read status first.

    def ready(self) -> None:
        """The service told systemd it is ready: from now on each completed pass may ping the watchdog."""
        self._ready.set()

    def run(self) -> None:
        custody = self._custody
        while not custody.stopping:
            due = self.tend()
            if self._ready.is_set() and custody.notice_fresh():
                with suppress(OSError):
                    self._notify("WATCHDOG=1")
            custody.wait(due)

    def tend(self) -> float:
        """One pass; return when the next is due at the latest, on the custody clock."""
        custody = self._custody
        now, held = custody.clock(), custody.held
        due = now + custody.times.notice_every
        if held is None:
            return due
        if held.phase == "acknowledged":
            if now >= self._next_try:
                self._clean(held)
            return min(due, self._next_try)
        if held.drain is None:
            if held.launch.observe():  # A leader that exited on its own: none of our drains ended it.
                custody.latch(held.grant, Drain("failed", EXITED))
                return now
            quiet = custody.quiet()
            return due if quiet is None else min(due, quiet)
        ending = custody.ending()
        state = held.launch.state
        if ending is not None and (isinstance(state, Leader) or (isinstance(state, Exited) and not state.reaped)):
            held.launch.end()
        if now >= self._next_try:
            self._release(held)
        return now + custody.times.kill_every

    def _release(self, held: Held) -> None:
        """Under the slot mutex, after the last look at custody: the live proof, a durable release-pending note,
        then at most one slot command (read-only status reconciliation after an uncertain release, else release)."""
        custody, grant = self._custody, held.grant
        answer: Released | Wait | SlotStatus | SlotUncertain | NotProved | str
        with custody.mutex:
            current = custody.held
            if current is None or current.grant != grant or current.phase == "acknowledged" or current.drain is None:
                return
            proof = held.launch.proved(custody.mutex)
            if isinstance(proof, NotProved):
                answer = proof
            elif self._pending_grant != grant and (noted := self._note_pending(grant)) is not None:
                answer = f"Voices could not record its pending release: {noted}"
            else:
                self._pending_grant = grant
                answer = self._release_or_reconcile(grant)
        if isinstance(answer, Released):
            custody.acknowledged(grant)  # Only local clean-up is retried from now on.
            self._next_try, self._noted, self._reaped, self._removed = _NEVER, False, False, False
            self._clean(held)
            return
        if isinstance(answer, NotProved):
            custody.unsettled(grant, f"Voices cannot yet prove its speech engine ended: {answer.reason}.")
            return
        if isinstance(answer, str):
            self._retry_later(held, answer)
            return
        if isinstance(answer, SlotStatus) and answer.state == "held" and answer.grant == grant:
            self._next_try = custody.clock()  # Confirmed still held: release on the next pass after watchdog ping.
            return
        if isinstance(answer, Wait):
            said = f"The DGX host answered wait: {answer.reason}"
        elif isinstance(answer, SlotStatus):
            said = f"The DGX host could not confirm whether {grant} is still held ({answer.state}): {answer.reason}"
        else:
            said = answer.reason
        self._retry_later(held, said)

    def _note_pending(self, grant: str) -> str | None:
        boot = self._kernel.boot_id()
        if isinstance(boot, Unreadable):
            return boot.reason
        try:
            self._store.note(LastSettle(grant, False, PENDING_REASON, boot, self._custody.clock(), pending=True))
        except (VoicesError, OSError) as error:
            return str(error)
        return None

    def _release_or_reconcile(self, grant: str) -> Released | Wait | SlotStatus | SlotUncertain:
        if self._reconcile_grant == grant:
            status = self._cli.status()
            if isinstance(status, SlotStatus):
                if status.state == "held" and status.grant == grant:
                    self._reconcile_grant = None
                    return status
                if status.state in ("vacant", "busy", "held"):
                    self._reconcile_grant = None
                    return Released(grant)
            return status
        answer = self._cli.release(grant)
        if isinstance(answer, SlotUncertain):
            self._reconcile_grant = grant
        return answer

    def _retry_later(self, held: Held, said: str) -> None:
        soon = held.drain is not None and held.drain.kind in ("handover", "step_aside")
        times = self._custody.times
        self._next_try = self._custody.clock() + (times.release_soon if soon else times.release_every)
        self._custody.unsettled(held.grant, said)

    def _clean(self, held: Held) -> None:
        """After the acknowledgement: note it, reap the leader, remove the record, retire the cgroup; what fails is
        tried again ``release_every`` seconds later, and nothing is released again."""
        custody = self._custody
        try:
            if not self._noted:
                boot = self._kernel.boot_id()
                if isinstance(boot, Unreadable):
                    raise OSError(boot.reason)
                with custody.mutex:
                    self._store.note(LastSettle(held.grant, True, None, boot, custody.clock()))
                self._noted = True
            state = held.launch.state
            if not self._reaped and isinstance(state, Exited) and not state.reaped:
                held.launch.reap()
            self._reaped = True
            if not self._removed:
                with custody.mutex:
                    self._store.remove(held.record)
                self._removed = True
        except GrantRecordError as error:
            self._exit(f"the grant record no longer holds the grant Voices released ({error})")
        except (VoicesError, OSError) as error:
            self._next_try = custody.clock() + custody.times.release_every
            custody.unsettled(held.grant, f"The DGX host took the GPU back, and Voices could not yet tidy up: {error}")
            return
        held.launch.retire()
        self._pending_grant = self._reconcile_grant = None
        custody.settled(held.grant)
