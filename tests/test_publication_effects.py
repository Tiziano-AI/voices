"""The exact on-disk sequence of each publication, flushes included, and the flush and lock it relies on.

A crash test cannot see whether bytes were flushed before the step that depends on them, so the order is pinned
here: every staged file is flushed before the committing entry; every entry is flushed before it counts; every
link or rename is flushed before the entry that records it is closed.
"""

import fcntl
import os
import sys
from threading import Barrier, Thread

import pytest
from fakes.crashing_disk import CrashingDisk
from publication_scenarios import PUBLICATION_ID, RENDER_TIMESTAMP, SCENARIOS

from voices.store import durable, publication_render
from voices.store.publication_journal import locked_journal

P = PUBLICATION_ID
REAL_FLUSH = durable._sync  # Read at import, before conftest's fixture replaces it for every test.
TMP, ENTRY = f".{P}.tmp", f"{P}.json"
NAME = f"{RENDER_TIMESTAMP}__hello-from-the-publication-test"


def journal_write(state: str) -> list[tuple[str, ...]]:
    return [
        ("write_file", ".publications", TMP, state),
        ("sync_file", ".publications", TMP),
        ("rename", ".publications", TMP, ENTRY),
        ("sync_directory", ".publications"),
    ]


CLOSE = [("unlink", ".publications", ENTRY), ("sync_directory", ".publications")]
STAGE_VOICE = [
    ("make_directory", "library", f".{P}.voice"),
    ("write_file", f".{P}.voice", "reference.wav"),
    ("sync_file", f".{P}.voice", "reference.wav"),
    ("write_file", f".{P}.voice", "reference.txt"),
    ("sync_file", f".{P}.voice", "reference.txt"),
    ("write_file", f".{P}.voice", "voice.json"),
    ("sync_file", f".{P}.voice", "voice.json"),
    ("sync_directory", f".{P}.voice"),
    ("sync_directory", "library"),
]


def clear(name: str) -> list[tuple[str, ...]]:
    return [
        ("unlink", name, "reference.txt"),
        ("unlink", name, "reference.wav"),
        ("unlink", name, "voice.json"),
        ("remove_directory", "library", name),
        ("sync_directory", "library"),
    ]


EXPECTED = {
    "render": [
        *journal_write("staging"),
        ("write_file", "test_voice", f".{P}.wav"),
        ("sync_file", "test_voice", f".{P}.wav"),
        ("write_file", "test_voice", f".{P}.json"),
        ("sync_file", "test_voice", f".{P}.json"),
        ("sync_directory", "test_voice"),
        *journal_write("committing"),
        ("link", "test_voice", f".{P}.wav", f"{NAME}.wav"),
        ("link", "test_voice", f".{P}.json", f"{NAME}.json"),  # The pair becomes visible here.
        ("sync_directory", "test_voice"),
        ("unlink", "test_voice", f".{P}.wav"),
        ("unlink", "test_voice", f".{P}.json"),
        ("sync_directory", "test_voice"),
        *CLOSE,
    ],
    "new_voice": [
        *journal_write("staging"),
        *STAGE_VOICE,
        *journal_write("committing"),
        ("rename", "library", f".{P}.voice", "test_voice"),  # The voice becomes visible here.
        ("sync_directory", "library"),
        *CLOSE,
    ],
    "overwrite": [
        *journal_write("staging"),
        *STAGE_VOICE,
        *journal_write("committing"),
        ("rename", "library", "test_voice", f".{P}.retired"),  # The id is absent from here...
        ("rename", "library", f".{P}.voice", "test_voice"),  # ...to here, where the replacement appears.
        ("sync_directory", "library"),
        *journal_write("cleaning"),
        *clear(f".{P}.retired"),
        *CLOSE,
    ],
    "delete": [
        *journal_write("committing"),
        ("rename", "library", "test_voice", f".{P}.deleted"),  # The voice disappears here.
        ("sync_directory", "library"),
        *journal_write("cleaning"),
        *clear(f".{P}.deleted"),
        *CLOSE,
    ],
}


@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda scenario: scenario.name)
def test_each_publication_makes_exactly_these_effects_in_this_order(scenario, tmp_path, monkeypatch):
    monkeypatch.setattr(publication_render, "utc_now_compact", lambda: RENDER_TIMESTAMP)
    scenario.prepare(tmp_path)
    with pytest.MonkeyPatch.context() as patch:
        disk = CrashingDisk(patch)
        scenario.act(tmp_path, False)
    assert disk.trace == EXPECTED[scenario.name]


def test_a_receipt_replaces_closing_the_entry_with_recording_it_done(tmp_path, monkeypatch):
    monkeypatch.setattr(publication_render, "utc_now_compact", lambda: RENDER_TIMESTAMP)
    render = SCENARIOS[0]
    render.prepare(tmp_path)
    with pytest.MonkeyPatch.context() as patch:
        disk = CrashingDisk(patch)
        render.act(tmp_path, True)
    assert disk.trace == [*EXPECTED["render"][: -len(CLOSE)], *journal_write("done")]


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS needs a full flush to reach stable storage")
def test_on_macos_a_flush_asks_the_drive_for_a_full_flush_and_falls_back_to_fsync(tmp_path, monkeypatch):
    calls: list[str] = []

    def full_flush(fd: int, command: int, *_args: object) -> int:
        assert command == fcntl.F_FULLFSYNC
        calls.append("full")
        if len(calls) == 2:
            raise OSError("this file system cannot full-flush")
        return 0

    monkeypatch.setattr(durable, "_sync", REAL_FLUSH)
    monkeypatch.setattr(durable.fcntl, "fcntl", full_flush)
    monkeypatch.setattr(durable.os, "fsync", lambda _fd: calls.append("fsync"))
    fd = durable.open_directory(tmp_path)
    try:
        durable.sync_directory(fd)
        durable.sync_directory(fd)
    finally:
        os.close(fd)
    assert calls == ["full", "full", "fsync"]


def test_a_real_flush_of_a_file_and_its_directory_succeeds_on_this_file_system(tmp_path, monkeypatch):
    monkeypatch.setattr(durable, "_sync", REAL_FLUSH)
    fd = durable.open_directory(tmp_path)
    try:
        durable.write_file(fd, "take.wav", b"RIFF")
        durable.sync_file(fd, "take.wav")
        durable.sync_directory(fd)
    finally:
        os.close(fd)
    assert (tmp_path / "take.wav").read_bytes() == b"RIFF"


def test_a_lock_file_create_that_loses_a_race_is_opened_again(tmp_path, monkeypatch):
    real_open = os.open
    refused: list[str] = []

    def lose_the_first_create(name, flags, *args, **kwargs):
        if name == ".lock" and not refused:
            refused.append(name)
            raise FileNotFoundError(name)  # What macOS reports to the loser of two creates of one new name.
        return real_open(name, flags, *args, **kwargs)

    monkeypatch.setattr(durable.os, "open", lose_the_first_create)
    with locked_journal(tmp_path) as journal:
        assert journal.publication_ids() == []
    assert refused == [".lock"]


def test_the_first_publications_racing_into_a_new_root_all_take_its_lock(tmp_path):
    failures: list[BaseException] = []

    def enter(root, barrier):
        barrier.wait(timeout=5)
        try:
            with locked_journal(root):
                pass
        except Exception as error:
            failures.append(error)

    for attempt in range(25):  # One unguarded race loses about half the time on macOS.
        barrier = Barrier(4)
        threads = [Thread(target=enter, args=(tmp_path / str(attempt), barrier)) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    assert failures == []
