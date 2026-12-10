"""A wall clock that moves only when a test moves it."""

from datetime import UTC, datetime, timedelta

START = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)


class FakeClock:
    """Return the same instant until :meth:`advance`; usable wherever a ``Callable[[], datetime]`` clock is."""

    def __init__(self, start: datetime = START) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> datetime:
        self.now += timedelta(seconds=seconds)
        return self.now
