"""The DGX Spark service's durable grant record, and the note of how its last grant was settled.

Both live in ``~/.local/state/voices/spark`` (:class:`~voices.spark.grant.SparkState`) and change only while the
service lock is held. The caller makes the grant's key ``G`` (``voices-<uuid4>``) and holds it before anything is
written. :meth:`GrantStore.write` records it whole: a new private file, flushed, linked into place without replacing a
record, then the folder flushed; the host may be asked with ``G`` only after it returns. Any exception means ``G`` must
not be asked with. :class:`RecordNotFlushed` means ``G`` may be on disk: the caller keeps it to settle (the host
acknowledges a release of a grant it never saw) and never asks with it. The record names the grant, when and on which
boot it was recorded and by which service process, never a cgroup: every grant is issued from the one place ``C``. A
record from an earlier boot names processes that cannot be alive. :func:`~voices.spark.grant.peek` reads it.

Whoever settles a grant notes the outcome beside the record, in ``settle.json``: released, with the boot id and the
boot-time clock reading of the acknowledgement, from which the hold-off after stepping aside is measured across
restarts; or kept, with what was not proved or what the host answered, which a stopped service's status shows. After
an acknowledgement only local clean-up is retried: :meth:`GrantStore.remove` can run again without another release.
"""

import json
import math
import os
import stat
from dataclasses import dataclass
from typing import Final

from voices.domain.errors import GrantRecordError, GrantUnsettledError
from voices.spark.custody.seam import BOOT_ID
from voices.spark.grant import RECORD, RECORD_NEW, SCHEMA, GrantRecord, ServiceLock, SparkState, peek, spark_missing
from voices.spark.slot_cli import GRANT, MAX_PID, json_line
from voices.store import durable

SETTLE: Final = "settle.json"
SETTLE_NEW: Final = ".settle.json.new"
MAX_NOTE_BYTES: Final = 8192
MAX_REASON: Final = 2000
_NOTE_KEYS: Final = frozenset(("schema", "grant", "released", "pending", "reason", "boot_id", "at"))
_READ: Final = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
_UNSETTLED: Final = "A GPU-slot grant is still recorded; it must be settled before another is recorded."


class RecordNotFlushed(GrantRecordError):
    """Writing the record of ``grant`` failed part-way: it may be on disk. Settle ``grant``; never ask with it."""

    def __init__(self, grant: str, reason: str) -> None:
        super().__init__(f"The grant record for {grant} may not be on disk ({reason}); it is settled, not used.")
        self.grant = grant


@dataclass(frozen=True, slots=True)
class LastSettle:
    """How ``grant`` was last settled: ``released`` (acknowledged by the host), ``pending`` (a release was sent and
    its outcome must be reconciled before any further release), or kept for ``reason``; noted at ``at`` on the
    boot-time clock of boot ``boot_id``."""

    grant: str
    released: bool
    reason: str | None
    boot_id: str
    at: float
    pending: bool = False

    def since(self, boot_id: str, now: float) -> float | None:
        """Seconds since this release, read on boot ``boot_id`` at ``now``; None when it was kept, or acknowledged on
        another boot, so no hold-off can still be running."""
        if not self.released or self.boot_id != boot_id:
            return None
        return max(0.0, now - self.at)


class GrantStore:
    """The grant record and the settle note, changed only while ``lock`` is held."""

    def __init__(self, state: SparkState, lock: ServiceLock) -> None:
        self._state = state
        self._lock = lock

    @property
    def state(self) -> SparkState:
        return self._state

    def recorded(self) -> GrantRecord | None:
        """The recorded grant, or None; :class:`GrantRecordError` for a record that does not read whole."""
        self._require_lock()
        return peek(self._state)

    def write(self, record: GrantRecord) -> None:
        """Record ``record`` (whose grant the caller made) durably, never replacing a record; see the module text."""
        self._require_lock()
        data = _encode(record)
        with self._state.directory() as spark_fd:
            if durable.entry(spark_fd, RECORD) is not None:
                raise GrantUnsettledError(_UNSETTLED)
            try:
                if durable.entry(spark_fd, RECORD_NEW) is not None:
                    durable.unlink(spark_fd, RECORD_NEW)  # Left by a crash before it was linked, or after.
                durable.write_file(spark_fd, RECORD_NEW, data, 0o600)
                durable.sync_file(spark_fd, RECORD_NEW)
                try:
                    durable.link(spark_fd, RECORD_NEW, RECORD)
                except FileExistsError:
                    durable.unlink(spark_fd, RECORD_NEW)
                    raise GrantUnsettledError(_UNSETTLED) from None
                durable.unlink(spark_fd, RECORD_NEW)
                durable.sync_directory(spark_fd)
            except OSError as error:
                raise RecordNotFlushed(record.grant, error.strerror or str(error)) from error

    def remove(self, record: GrantRecord) -> None:
        """Remove ``record`` once its grant is acknowledged released, and flush the folder. Run again after a failure
        it finishes the clean-up (a record already gone is fine); a record naming another grant is left, refused."""
        self._require_lock()
        on_disk = peek(self._state)
        if on_disk is not None and on_disk != record:
            raise GrantRecordError(f"{self._state.spark / RECORD} no longer holds {record.grant}; it is left as it is.")
        with self._state.directory() as spark_fd:
            if on_disk is not None:
                durable.unlink(spark_fd, RECORD)
            durable.sync_directory(spark_fd)

    def note(self, settle: LastSettle) -> None:
        """Note how a grant was settled, replacing the last note: written whole beside, flushed, renamed into place."""
        self._require_lock()
        data = _encode_note(settle)
        with self._state.directory() as spark_fd:
            if durable.entry(spark_fd, SETTLE_NEW) is not None:
                durable.unlink(spark_fd, SETTLE_NEW)
            durable.write_file(spark_fd, SETTLE_NEW, data, 0o600)
            durable.sync_file(spark_fd, SETTLE_NEW)
            durable.rename(spark_fd, SETTLE_NEW, SETTLE)
            durable.sync_directory(spark_fd)

    def _require_lock(self) -> None:
        if not self._lock.held:
            raise RuntimeError("The grant record and its settle note change only while the service lock is held.")


def last_settle(state: SparkState) -> LastSettle | None:
    """The settle note as it stands, read without the lock (what a status and the hold-off read): None when there is
    none; :class:`GrantRecordError` when it does not read whole."""
    if spark_missing(state):
        return None
    path = state.spark / SETTLE
    with state.directory() as spark_fd:
        try:
            fd = os.open(SETTLE, _READ, dir_fd=spark_fd)
        except FileNotFoundError:
            return None
        except OSError as error:
            raise GrantRecordError(f"The settle note {path} cannot be opened: {error.strerror or error}.") from error
        data = b""
        try:
            if stat.S_ISREG(os.fstat(fd).st_mode):
                while len(data) <= MAX_NOTE_BYTES and (chunk := os.read(fd, MAX_NOTE_BYTES + 1 - len(data))):
                    data += chunk
        except OSError as exc:
            raise GrantRecordError(f"The settle note {path} cannot be read: {exc.strerror or exc}.") from exc
        finally:
            os.close(fd)
    note = _decode_note(data)
    if note is None:
        raise GrantRecordError(f"The settle note {path} does not read whole.")
    return note


def _encode(record: GrantRecord) -> bytes:
    """The record's one JSON line, in the form :func:`~voices.spark.grant.peek` reads."""
    if not GRANT.fullmatch(record.grant) or not BOOT_ID.fullmatch(record.boot_id) or record.recorded_at.tzinfo is None:
        raise ValueError(f"not a recordable grant: {record}")
    if not 0 < record.service_pid <= MAX_PID:
        raise ValueError(f"not a service process id: {record.service_pid}")
    doc: dict[str, object] = {
        "schema": SCHEMA,
        "grant": record.grant,
        "recorded_at": record.recorded_at.isoformat(),
        "boot_id": record.boot_id,
        "service_pid": record.service_pid,
    }
    return (json.dumps(doc) + "\n").encode()


def _encode_note(note: LastSettle) -> bytes:
    if (
        not GRANT.fullmatch(note.grant)
        or not BOOT_ID.fullmatch(note.boot_id)
        or not math.isfinite(note.at)
        or (note.released and note.pending)
    ):
        raise ValueError(f"not a notable settle: {note}")
    reason = None if note.reason is None else note.reason[:MAX_REASON]

    def _dump(text: str | None) -> bytes:
        doc: dict[str, object] = {
            "schema": SCHEMA,
            "grant": note.grant,
            "released": note.released,
            "pending": note.pending,
            "reason": text,
            "boot_id": note.boot_id,
            "at": note.at,
        }
        return (json.dumps(doc) + "\n").encode()

    encoded = _dump(reason)
    if reason is not None and len(encoded) > MAX_NOTE_BYTES:
        low, high = 0, len(reason)
        while low < high:
            mid = (low + high + 1) // 2
            if len(_dump(reason[:mid] + "...")) <= MAX_NOTE_BYTES:
                low = mid
            else:
                high = mid - 1
        encoded = _dump(reason[:low] + ("..." if low < len(reason) else ""))
    return encoded


def _decode_note(data: bytes) -> LastSettle | None:
    doc = json_line(data) if 0 < len(data) <= MAX_NOTE_BYTES else None
    if not isinstance(doc, dict) or set(doc) != _NOTE_KEYS or type(doc["schema"]) is not int or doc["schema"] != SCHEMA:
        return None
    grant, released, pending, reason, boot, at = (
        doc[key] for key in ("grant", "released", "pending", "reason", "boot_id", "at")
    )
    if (
        not isinstance(grant, str)
        or not GRANT.fullmatch(grant)
        or not isinstance(released, bool)
        or not isinstance(pending, bool)
        or (released and pending)
    ):
        return None
    if not (reason is None or isinstance(reason, str)) or not isinstance(boot, str) or not BOOT_ID.fullmatch(boot):
        return None
    seconds = _seconds(at)
    return None if seconds is None else LastSettle(grant, released, reason, boot, seconds, pending=pending)


def _seconds(value: object) -> float | None:
    """A finite number of seconds, as JSON gives it; never a boolean, an infinity or an integer past a float."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        seconds = float(value)
    except OverflowError:
        return None
    return seconds if math.isfinite(seconds) else None
