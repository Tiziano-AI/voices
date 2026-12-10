"""When the DGX Spark service may next ask the host for its GPU: courtesy towards the other studio, not fairness.

Two rules, both checked where an ask is admitted. The **cadence**: once the host answers ``wait``, answers nothing
clear, or memory sends a grant back, the next ask is due at that receipt plus one draw of 10 to 20 seconds, never
sooner and never growing. The **hold-off**: once the host has acknowledged a release, no new grant is asked for until
35 s after it, when a status read since then said ``vacant`` and none said otherwise, or else 169 s after it (the
host's restore plus re-yield, 159 s on 10 December, and local-image's 10 s retry); it ends early once a status shows
another studio holding the GPU. The release's time is the settle note beside the grant record
(:class:`~voices.spark.custody.grant_store.LastSettle`) on the boot-time clock, so a restarted service holds off as
the one before it would have. Statuses live in memory only: a restarted service has read none, so it holds off the
long way until its first ``vacant``.
"""

import random
import threading
from collections.abc import Callable
from typing import Final

from voices.spark.custody.grant_store import LastSettle
from voices.spark.slot_cli import OWNER, SlotStatus, SlotUncertain

ASK_AFTER: Final = (10.0, 20.0)
HOLD_SHORT: Final = 35.0
HOLD_LONG: Final = 169.0
_NEVER: Final = float("-inf")

Draw = Callable[[float, float], float]


class Courtesy:
    """The next ask's time and what statuses said since the last release; ``draw`` is the uniform draw, ``holds``
    the short and the long hold-off."""

    def __init__(self, *, draw: Draw = random.uniform, holds: tuple[float, float] = (HOLD_SHORT, HOLD_LONG)) -> None:
        self._lock = threading.Lock()
        self._draw = draw
        self._holds = holds
        self._next_ask = _NEVER
        self._vacant = _NEVER  # When a status last said vacant...
        self._otherwise = _NEVER  # ...anything else that is not another studio holding...
        self._other_holds = _NEVER  # ...or another studio holding the GPU.

    def waited(self, at: float) -> None:
        """An ask was answered ``wait`` or nothing clear, or memory sent the grant back, at ``at``."""
        low, high = ASK_AFTER
        with self._lock:
            self._next_ask = at + self._draw(low, high)

    def ask_due(self) -> float:
        """When the next ask may go, on the clock :meth:`waited` was given."""
        with self._lock:
            return self._next_ask

    def saw(self, status: SlotStatus | SlotUncertain, at: float) -> None:
        """Keep what one status read at ``at`` says for the hold-off."""
        with self._lock:
            if isinstance(status, SlotStatus) and status.state == "busy" and status.owner not in (None, OWNER):
                self._other_holds = at
            elif isinstance(status, SlotStatus) and status.state == "vacant":
                self._vacant = at
            else:
                self._otherwise = at

    def holding_off(self, last: LastSettle | None, boot_id: str, now: float) -> float | None:
        """When the hold-off after ``last`` ends (on the boot-time clock of boot ``boot_id``), or None when none runs:
        no release was acknowledged on this boot, its time is over, or another studio was seen holding since."""
        since = None if last is None else last.since(boot_id, now)
        if since is None:
            return None
        released = now - since
        with self._lock:
            if self._other_holds >= released:
                return None
            vacant = self._vacant >= released and self._otherwise < released
        until = released + self._holds[0 if vacant else 1]
        return until if now < until else None
