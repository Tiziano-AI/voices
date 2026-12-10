"""The DGX Spark service's GPU-slot grant: recorded before the host is asked, kept until confirmed released.

One grant is one worker's whole life (``voices-<uuid4>``). Holding the service lock, the service writes
``spark/grant.json`` under ``~/.local/state/voices`` (0700, outside ``compute/``) before its first ``reserve`` and
removes it only after ``released`` for that grant. Unreadable records are refused and left untouched.
"""

import errno
import fcntl
import json
import os
import re
import stat
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, Literal

from voices.domain.errors import GrantRecordError, GrantUnsettledError, SparkStateError, SparkStateUnavailableError
from voices.spark.slot_cli import GRANT, MAX_PID, Released, SlotCli, SlotUncertain, Wait, json_line
from voices.store import durable

STATE_ROOT: Final = Path("~/.local/state/voices")
SPARK: Final = "spark"
RECORD: Final = "grant.json"
RECORD_NEW: Final = ".grant.json.new"
LOCK: Final = "model.lock"
SCHEMA: Final = 1
SETTLE_INTERVAL: Final = 0.25
LOCK_EVERY: Final = 1.0
MAX_RECORD_BYTES: Final = 4096
BOOT_ID: Final = Path("/proc/sys/kernel/random/boot_id")
_BOOT: Final = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_KEYS: Final = frozenset(("schema", "grant", "recorded_at", "boot_id", "service_pid"))
_READ_FLAGS: Final = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
_UNSETTLED: Final = "A GPU-slot grant is still recorded; it must be settled before another is recorded."
# What an OS error says about a path that no later try changes: a link, not a directory or file of the kind needed,
# or not this user's to use.
_LASTING: Final = frozenset((errno.ELOOP, errno.ENOTDIR, errno.EISDIR, errno.EEXIST, errno.EACCES, errno.EPERM))


def new_grant() -> str:
    """A grant id never used before."""
    return f"voices-{uuid.uuid4()}"


def linux_boot_id() -> str:
    """This boot's id, as the Linux kernel gives it."""
    return BOOT_ID.read_text(encoding="ascii").strip()


def _utc_now() -> datetime:
    return datetime.now(UTC)


def lasting(error: OSError) -> bool:
    """Whether an OS error shows a path unsafe or not this user's to use, which no later try cures. Any other (an
    I/O error, a full disk, a busy or exhausted resource) may not come again."""
    return error.errno in _LASTING


def _state_error(doing: str, error: OSError) -> SparkStateError | SparkStateUnavailableError:
    words = "it is a link" if error.errno == errno.ELOOP else (error.strerror or str(error))
    if lasting(error):
        return SparkStateError(f"{doing}: {words}.")
    return SparkStateUnavailableError(f"{doing}: {words}. A later try may succeed.")


@dataclass(frozen=True, slots=True)
class GrantRecord:
    """A recorded grant, with when, on which boot and by which service process it was recorded. Those facts are for
    the operator: the service never signals a process an earlier instance recorded."""

    grant: str
    recorded_at: datetime
    boot_id: str
    service_pid: int


class SparkState:
    """``~/.local/state/voices`` (``root``) and its ``spark/`` folder, both private to this user (mode 0700)."""

    def __init__(self, root: Path = STATE_ROOT) -> None:
        self.root = root.expanduser().absolute()
        self.spark = self.root / SPARK

    def prepare(self) -> None:
        """Create the root and ``spark/`` private where missing; refuse either when it is a link, not a directory,
        not this user's or not mode exactly 0700. Nothing else under the root is created or touched."""
        try:
            durable.make_directories(self.root.parent)
            parent_fd = os.open(self.root.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
            try:
                _make_private(parent_fd, self.root.name)
            finally:
                os.close(parent_fd)
            with _private(self.root, None) as root_fd:
                _make_private(root_fd, SPARK)
        except OSError as exc:
            raise _state_error(f"Cannot prepare {self.spark}", exc) from exc
        with self.directory():
            pass

    @contextmanager
    def directory(self) -> Iterator[int]:
        """Open ``spark/`` through the root without following a link at either, both checked private."""
        with _private(self.root, None) as root_fd, _private(self.spark, root_fd) as spark_fd:
            yield spark_fd


class ServiceLock:
    """The per-user service lock, ``spark/model.lock``.

    The service takes it before it reads or writes a grant and keeps it. Its worker inherits the descriptor, so the
    lock stays taken until every process of that service is gone, and only then can a new service settle.
    """

    def __init__(self, fd: int) -> None:
        self._fd: int | None = fd

    @classmethod
    def try_take(cls, state: SparkState) -> "ServiceLock | None":
        """Take the lock without waiting; None while another process (or an earlier worker) holds it. A lock that is
        a link, not a regular file or not this user's is refused (:class:`SparkStateError`)."""
        path = state.spark / LOCK
        with state.directory() as spark_fd:
            try:
                existing = durable.entry(spark_fd, LOCK)
            except OSError as exc:
                raise _state_error(f"Cannot inspect the service lock {path}", exc) from exc
            if existing is not None and (not stat.S_ISREG(existing.st_mode) or existing.st_uid != os.getuid()):
                raise SparkStateError(f"The service lock {path} must be a regular file of this user's.")
            try:
                fd = durable.open_lock(spark_fd, LOCK)
            except OSError as exc:
                try:
                    after = durable.entry(spark_fd, LOCK)
                except OSError:
                    after = None
                if after is not None and (not stat.S_ISREG(after.st_mode) or after.st_uid != os.getuid()):
                    raise SparkStateError(f"The service lock {path} must be a regular file of this user's.") from exc
                raise _state_error(f"Cannot open the service lock {path}", exc) from exc
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                raise SparkStateError(f"The service lock {path} must be a regular file of this user's.")
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return None
        except OSError as exc:
            os.close(fd)
            raise _state_error(f"Cannot take the service lock {path}", exc) from exc
        except BaseException:
            os.close(fd)
            raise
        return cls(fd)

    @classmethod
    def take(cls, state: SparkState, stop: threading.Event, *, every: float = LOCK_EVERY) -> "ServiceLock | None":
        """Take the lock once every process of an earlier service, its worker included, has let it go: try every
        ``every`` seconds and never signal anyone. None if ``stop`` is set first."""
        while (lock := cls.try_take(state)) is None:
            if stop.wait(every):
                return None
        return lock

    @property
    def held(self) -> bool:
        return self._fd is not None

    def fileno(self) -> int:
        """The lock's descriptor, close-on-exec; a worker gets it only when passed explicitly."""
        if self._fd is None:
            raise ValueError("The service lock has been given up.")
        return self._fd

    def close(self) -> None:
        """Give up this descriptor; the lock is free once no inherited copy remains either."""
        fd, self._fd = self._fd, None
        if fd is not None:
            os.close(fd)


class Grants:
    """The service's grant record and its settlement, used only while ``lock`` is held."""

    def __init__(
        self,
        state: SparkState,
        lock: ServiceLock,
        cli: SlotCli,
        *,
        now: Callable[[], datetime] = _utc_now,
        boot_id: Callable[[], str] = linux_boot_id,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._state = state
        self._lock = lock
        self._cli = cli
        self._now = now
        self._boot_id = boot_id
        self._clock = clock
        self._sleep = sleep

    def recorded(self) -> GrantRecord | None:
        """The recorded grant, or None. Raise :class:`GrantRecordError` for a record that does not read whole."""
        with self._directory() as spark_fd:
            return _read(spark_fd, self._state.spark / RECORD)

    def record(self) -> GrantRecord:
        """Record a new grant and return it once it is durable: a whole new private file, flushed, linked into place
        without replacing a record, and the folder flushed. Ask the host with it only after this returns."""
        record = GrantRecord(new_grant(), self._now(), self._boot_id(), os.getpid())
        data = _encode(record)
        with self._directory() as spark_fd:
            if durable.entry(spark_fd, RECORD) is not None:
                raise GrantUnsettledError(_UNSETTLED)
            if durable.entry(spark_fd, RECORD_NEW) is not None:
                durable.unlink(spark_fd, RECORD_NEW)  # Left by a crash before it was linked, or after.
            durable.write_file(spark_fd, RECORD_NEW, data, 0o600)
            durable.sync_file(spark_fd, RECORD_NEW)
            try:
                durable.link(spark_fd, RECORD_NEW, RECORD)
            except FileExistsError as exc:
                durable.unlink(spark_fd, RECORD_NEW)
                raise GrantUnsettledError(_UNSETTLED) from exc
            durable.unlink(spark_fd, RECORD_NEW)
            durable.sync_directory(spark_fd)
        return record

    def settle(
        self, record: GrantRecord, within: float, *, interval: float = SETTLE_INTERVAL
    ) -> Released | Wait | SlotUncertain:
        """Release ``record``'s grant until the host answers ``released``, then remove the record.

        At least one release is sent; another follows ``interval`` seconds later only if it can end, at the client's
        timeout, within ``within`` seconds of the start. Unless the host answered ``released``, the record stays and
        the last answer is returned. The caller has reaped any worker it started under this grant.
        """
        self._require_lock()
        deadline = self._clock() + within
        while True:
            answer = self._cli.release(record.grant)
            if isinstance(answer, Released):
                self._remove(record)
                return answer
            if self._clock() + interval + self._cli.timeout > deadline:
                return answer
            self._sleep(interval)

    def _remove(self, record: GrantRecord) -> None:
        with self._directory() as spark_fd:
            on_disk = _read(spark_fd, self._state.spark / RECORD)
            if on_disk is None:
                return
            if on_disk != record:
                raise GrantRecordError(
                    f"{self._state.spark / RECORD} no longer holds {record.grant}; it is left as it is."
                )
            durable.unlink(spark_fd, RECORD)
            durable.sync_directory(spark_fd)

    @contextmanager
    def _directory(self) -> Iterator[int]:
        self._require_lock()
        with self._state.directory() as spark_fd:
            yield spark_fd

    def _require_lock(self) -> None:
        if not self._lock.held:
            raise RuntimeError("The grant record is used and settled only while the service lock is held.")


def spark_missing(state: SparkState) -> bool:
    """True only when ``state.root`` or ``state.spark`` inside a verified private root is absent by ENOENT."""
    try:
        root_fd = durable.open_directory(state.root)
    except FileNotFoundError:
        return True
    except OSError as exc:
        raise _state_error(f"Cannot inspect {state.root}", exc) from exc
    try:
        info = os.fstat(root_fd)
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            mode = stat.S_IMODE(info.st_mode)
            raise SparkStateError(
                f"{state.root} must be this user's private directory (mode 0700), not mode {mode:04o}."
            )
        try:
            return durable.entry(root_fd, SPARK) is None
        except OSError as exc:
            raise _state_error(f"Cannot inspect {state.spark}", exc) from exc
    finally:
        os.close(root_fd)


def peek(state: SparkState) -> GrantRecord | None:
    """The recorded grant as it stands, read without the lock and without creating anything: what a status shows.
    None when nothing is recorded, or ``spark/`` does not exist; :class:`SparkStateError` or
    :class:`GrantRecordError` when it cannot be read safely."""
    if spark_missing(state):
        return None
    with state.directory() as spark_fd:
        return _read(spark_fd, state.spark / RECORD)


StopSettle = Literal["lock_held", "nothing_recorded", "released", "kept"]


def settle_after_stop(
    state: SparkState,
    cli: SlotCli,
    within: float,
    *,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[StopSettle, Released | Wait | SlotUncertain | None]:
    """Settle what a stopped service left: nothing while its lock is taken (the service, or a worker it left, still
    runs); otherwise release the recorded grant every ``SETTLE_INTERVAL`` seconds until the host confirms, within
    ``within`` seconds, and keep the record unless it does. Returns what happened and the host's last answer."""
    if spark_missing(state):
        return "nothing_recorded", None  # Verified ENOENT: no service ever ran here; nothing is created.
    lock = ServiceLock.try_take(state)
    if lock is None:
        return "lock_held", None
    try:
        grants = Grants(state, lock, cli, clock=clock, sleep=sleep)
        record = grants.recorded()
        if record is None:
            return "nothing_recorded", None
        answer = grants.settle(record, within)
        return ("released" if isinstance(answer, Released) else "kept"), answer
    finally:
        lock.close()


@contextmanager
def _private(path: Path, parent_fd: int | None) -> Iterator[int]:
    try:
        fd = durable.open_directory(path if parent_fd is None else path.name, dir_fd=parent_fd)
    except OSError as exc:
        raise _state_error(f"Cannot open the directory {path}", exc) from exc
    try:
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            mode = stat.S_IMODE(info.st_mode)
            raise SparkStateError(f"{path} must be this user's private directory (mode 0700), not mode {mode:04o}.")
        yield fd
    finally:
        os.close(fd)


def _make_private(parent_fd: int, name: str) -> None:
    """Create ``name`` in the open folder with mode exactly 0700 when it is missing, and flush the folder."""
    if durable.entry(parent_fd, name) is not None:
        return
    try:
        durable.make_directory(parent_fd, name, 0o700)
    except FileExistsError:
        return  # Made meanwhile by another process; it is checked like any existing folder.
    fd = durable.open_directory(name, dir_fd=parent_fd)
    try:
        os.fchmod(fd, 0o700)  # The umask could have taken bits from mkdir's mode.
    finally:
        os.close(fd)
    durable.sync_directory(parent_fd)


def _encode(record: GrantRecord) -> bytes:
    if not GRANT.fullmatch(record.grant) or not _BOOT.fullmatch(record.boot_id) or record.recorded_at.tzinfo is None:
        raise ValueError(f"not a recordable grant: {record}")
    doc: dict[str, object] = {
        "schema": SCHEMA,
        "grant": record.grant,
        "recorded_at": record.recorded_at.isoformat(),
        "boot_id": record.boot_id,
        "service_pid": record.service_pid,
    }
    return (json.dumps(doc) + "\n").encode()


def _read(spark_fd: int, path: Path) -> GrantRecord | None:
    try:
        fd = os.open(RECORD, _READ_FLAGS, dir_fd=spark_fd)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise GrantRecordError(f"The grant record {path} cannot be opened: {exc.strerror or exc}.") from exc
    data = b""
    try:
        if stat.S_ISREG(os.fstat(fd).st_mode):
            while len(data) <= MAX_RECORD_BYTES and (chunk := os.read(fd, MAX_RECORD_BYTES + 1 - len(data))):
                data += chunk
    except OSError as exc:
        raise GrantRecordError(f"The grant record {path} cannot be read: {exc.strerror or exc}.") from exc
    finally:
        os.close(fd)
    record = _decode(data)
    if record is None:
        raise GrantRecordError(f"The grant record {path} does not read whole; settle or remove it by hand.")
    return record


def _decode(data: bytes) -> GrantRecord | None:
    doc = json_line(data) if 0 < len(data) <= MAX_RECORD_BYTES else None
    if not isinstance(doc, dict) or set(doc) != _KEYS:
        return None
    schema, grant, at, boot, pid = (doc[key] for key in ("schema", "grant", "recorded_at", "boot_id", "service_pid"))
    if type(schema) is not int or schema != SCHEMA or type(pid) is not int or not 0 < pid <= MAX_PID:
        return None
    if not isinstance(grant, str) or not GRANT.fullmatch(grant):
        return None
    if not isinstance(boot, str) or not _BOOT.fullmatch(boot):
        return None
    try:
        recorded_at = datetime.fromisoformat(at) if isinstance(at, str) else None
    except ValueError:
        return None
    if recorded_at is None or recorded_at.tzinfo is None:
        return None
    return GrantRecord(grant, recorded_at, boot, pid)
