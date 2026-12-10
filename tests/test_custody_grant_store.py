"""The grant record keeps the key its caller made, a write that fails part-way keeps that key to settle, and the note
of the last settle carries the release time across restarts (`voices.spark.custody.grant_store`)."""

import json
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from custody_tree import BOOT, EARLIER_BOOT

from voices.domain.errors import GrantRecordError, GrantUnsettledError
from voices.spark.custody import grant_store
from voices.spark.custody.grant_store import SETTLE, GrantStore, LastSettle, RecordNotFlushed, last_settle
from voices.spark.grant import RECORD, RECORD_NEW, GrantRecord, ServiceLock, SparkState, new_grant, peek
from voices.store import durable

AT = datetime(2026, 12, 10, 13, 0, tzinfo=UTC)


@pytest.fixture
def state(tmp_path: Path) -> SparkState:
    state = SparkState(tmp_path / "state")
    state.prepare()
    return state


@pytest.fixture
def store(state: SparkState) -> Iterator[GrantStore]:
    lock = ServiceLock.try_take(state)
    assert lock is not None
    yield GrantStore(state, lock)
    lock.close()


def record(grant: str | None = None, boot: str = BOOT) -> GrantRecord:
    return GrantRecord(grant or new_grant(), AT, boot, 4100)


def test_the_record_holds_the_key_its_caller_made_in_the_form_peek_reads(store: GrantStore, state: SparkState) -> None:
    mine = record()
    store.write(mine)
    assert store.recorded() == mine
    assert peek(state) == mine
    doc = json.loads((state.spark / RECORD).read_text())
    assert set(doc) == {"schema", "grant", "recorded_at", "boot_id", "service_pid"}  # No cgroup path.
    assert not (state.spark / RECORD_NEW).exists()
    assert (state.spark / RECORD).stat().st_mode & 0o777 == 0o600


def test_a_second_record_is_refused_and_the_first_kept(store: GrantStore) -> None:
    first = record()
    store.write(first)
    with pytest.raises(GrantUnsettledError):
        store.write(record())
    assert store.recorded() == first


def test_a_write_whose_flush_fails_keeps_the_key_to_settle(store: GrantStore, monkeypatch: pytest.MonkeyPatch) -> None:
    mine = record()

    def failing(_fd: int) -> None:
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(durable, "sync_directory", failing)
    with pytest.raises(RecordNotFlushed) as raised:
        store.write(mine)
    assert raised.value.grant == mine.grant
    assert store.recorded() == mine  # Linked, perhaps not durable: settled under exactly this key.
    monkeypatch.undo()
    store.remove(mine)
    assert store.recorded() is None


def test_a_write_that_fails_before_the_link_also_names_its_key(
    store: GrantStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    mine = record()

    def failing(_dir: int, _name: str) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(durable, "sync_file", failing)
    with pytest.raises(RecordNotFlushed) as raised:
        store.write(mine)
    assert raised.value.grant == mine.grant
    monkeypatch.undo()
    assert store.recorded() is None
    store.write(record())  # The leftover new file does not stand in the way.


def test_removal_after_the_acknowledgement_is_retried_alone(store: GrantStore, monkeypatch: pytest.MonkeyPatch) -> None:
    mine = record()
    store.write(mine)
    real_sync = durable.sync_directory
    flushes: list[int] = []

    def failing_once(fd: int) -> None:
        flushes.append(fd)
        if len(flushes) == 1:
            raise OSError(5, "Input/output error")
        real_sync(fd)

    monkeypatch.setattr(durable, "sync_directory", failing_once)
    with pytest.raises(OSError):
        store.remove(mine)
    assert store.recorded() is None  # Unlinked; only its flush failed.
    store.remove(mine)  # Finishes the clean-up: the folder is flushed again.
    assert len(flushes) == 2


def test_removal_refuses_a_record_of_another_grant(store: GrantStore) -> None:
    theirs = record()
    store.write(theirs)
    with pytest.raises(GrantRecordError):
        store.remove(record())
    assert store.recorded() == theirs


def test_the_store_changes_nothing_without_the_lock(state: SparkState) -> None:
    lock = ServiceLock.try_take(state)
    assert lock is not None
    store = GrantStore(state, lock)
    lock.close()
    with pytest.raises(RuntimeError):
        store.write(record())


def test_the_release_time_survives_a_restart_and_ends_with_its_boot(store: GrantStore, state: SparkState) -> None:
    grant = new_grant()
    store.note(LastSettle(grant, True, None, BOOT, 5000.25))
    read = last_settle(state)  # What a later service reads, without the lock.
    assert read == LastSettle(grant, True, None, BOOT, 5000.25)
    assert read.since(BOOT, 5035.25) == 35.0
    assert read.since(EARLIER_BOOT, 5035.25) is None  # Another boot: no hold-off can still run.
    store.note(LastSettle(grant, False, "the DGX host answered wait (host_changing): restoring", BOOT, 5100.0))
    kept = last_settle(state)
    assert kept is not None and kept.since(BOOT, 5200.0) is None and kept.reason is not None


@pytest.mark.parametrize(
    "doc",
    [
        {
            "schema": 1,
            "grant": "voices-1",
            "released": True,
            "pending": False,
            "reason": None,
            "boot_id": BOOT,
            "at": 1.0,
        },
        {
            "schema": 1,
            "grant": new_grant(),
            "released": 1,
            "pending": False,
            "reason": None,
            "boot_id": BOOT,
            "at": 1.0,
        },
        {
            "schema": 1,
            "grant": new_grant(),
            "released": True,
            "pending": True,
            "reason": None,
            "boot_id": BOOT,
            "at": 1.0,
        },
        {
            "schema": 1,
            "grant": new_grant(),
            "released": True,
            "pending": False,
            "reason": None,
            "boot_id": BOOT,
            "at": True,
        },
        {
            "schema": 1,
            "grant": new_grant(),
            "released": True,
            "pending": False,
            "reason": None,
            "boot_id": BOOT,
            "at": 10**400,
        },
        {"schema": 1, "grant": new_grant(), "released": True, "reason": None, "boot_id": BOOT, "at": 1.0},
        {"schema": 1, "grant": new_grant(), "released": True, "pending": False, "reason": None, "boot_id": BOOT},
    ],
)
def test_a_note_that_does_not_read_whole_is_refused(state: SparkState, doc: dict[str, object]) -> None:
    (state.spark / SETTLE).write_text(json.dumps(doc) + "\n")
    with pytest.raises(GrantRecordError):
        last_settle(state)


def test_a_pending_note_round_trips_and_never_anchors_hold_off(store: GrantStore, state: SparkState) -> None:
    grant = new_grant()
    pending = LastSettle(grant, False, "waiting for confirmation", BOOT, 5000.0, pending=True)
    store.note(pending)
    assert last_settle(state) == pending and pending.since(BOOT, 5010.0) is None
    with pytest.raises(ValueError):
        store.note(LastSettle(grant, True, None, BOOT, 5000.0, pending=True))


def test_no_note_and_no_state_read_as_none(tmp_path: Path, state: SparkState) -> None:
    assert last_settle(state) is None
    assert last_settle(SparkState(tmp_path / "never")) is None
    assert not (tmp_path / "never").exists()


def test_a_note_cannot_carry_an_infinite_time(store: GrantStore) -> None:
    with pytest.raises(ValueError):
        store.note(LastSettle(new_grant(), True, None, BOOT, float("inf")))
    assert grant_store.MAX_REASON < grant_store.MAX_NOTE_BYTES


def test_a_note_with_heavy_json_escapes_stays_within_max_note_bytes_and_round_trips(
    state: SparkState, store: GrantStore
) -> None:
    grant = new_grant()
    store.note(LastSettle(grant, False, "\x00" * 2000, BOOT, 42.0))
    assert (state.spark / SETTLE).stat().st_size <= grant_store.MAX_NOTE_BYTES
    read_back = last_settle(state)
    assert read_back is not None and read_back.grant == grant and read_back.reason is not None
