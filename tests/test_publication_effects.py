"""The exact on-disk sequence of each publication and of a job's life, flushes included, and the flush and lock
they rely on.

A crash test cannot see whether bytes were flushed before the step that depends on them, so the order is pinned
here: a staged file or folder is made empty and its identity journaled before anything is written into it; every
staged file, and the folder holding the published name, is flushed before the committing entry; every entry is
flushed before it counts; every link or rename is flushed before the entry that records it is closed. A job's record
is flushed before it is shown, and a file it names is flushed before that record.
"""

import fcntl
import os
import sys
from threading import Barrier, Thread

import pytest
from fakes.crashing_disk import CrashingDisk
from fakes.engine import FakeEngine
from helpers import seed_voice
from job_scenarios import drain, runner
from publication_scenarios import PUBLICATION_ID, RENDER_TIMESTAMP, SCENARIOS

from voices.jobs.stages import PreviewJob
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
    *journal_write("staging"),  # Now with the staged folder's identity, before anything goes into it.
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
        ("write_file", "test_voice", f".{P}.wav"),  # Both made empty...
        ("write_file", "test_voice", f".{P}.json"),
        *journal_write("staging"),  # ...their identities journaled, and only then filled.
        ("fill_file", "test_voice", f".{P}.wav"),
        ("sync_file", "test_voice", f".{P}.wav"),
        ("fill_file", "test_voice", f".{P}.json"),
        ("sync_file", "test_voice", f".{P}.json"),
        ("sync_directory", "test_voice"),
        ("sync_directory", "outputs"),  # The voice's folder is durable in the outputs too.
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


REF = "ref.wav"  # The captured reference, named by its digest.
RECORD = [  # A record replaced in one rename, flushed before the book shows it.
    ("sync_file", "<job>", ".job.json.tmp"),
    ("rename", "<job>", ".job.json.tmp", "job.json"),
    ("sync_directory", "<job>"),
]
PREVIEW_LIFE = [
    ("make_directory", "jobs", ".new-<job>"),
    ("write_file", ".new-<job>", REF),
    ("sync_file", ".new-<job>", REF),  # The record names its bytes by digest.
    ("write_file", ".new-<job>", "job.json"),
    ("sync_file", ".new-<job>", "job.json"),
    ("sync_directory", ".new-<job>"),  # The folder is whole before its name appears.
    ("rename", "jobs", ".new-<job>", "<job>"),
    ("sync_directory", "jobs"),  # The submission is answered only once its job is durable.
    ("write_file", "<job>", ".job.json.tmp", "running"),
    *RECORD,  # A restart that finds it running counts the interruption.
    ("write_file", "<job>", "stage-0.wav"),
    ("sync_file", "<job>", "stage-0.wav"),  # Its name is made durable by the record saved next in this folder.
    ("write_file", "<job>", ".job.json.tmp", "done"),
    *RECORD,
    ("unlink", "<job>", REF),  # Read by no stage left; unflushed: a start removes it again.
]


def preview_life(base) -> list[tuple[str, ...]]:
    """Submit and run a one-voice preview; return its effects, its job named ``<job>``."""
    seed_voice(base / "library")
    jobs = runner(base, FakeEngine())
    with pytest.MonkeyPatch.context() as patch:
        disk = CrashingDisk(patch)
        job = jobs.submit(PreviewJob(voice_ids=("test_voice",), text="One."), client_key="one")
        drain(jobs)
    reference = str((job.stages[0].input or {})["reference"])
    named = [tuple(part.replace(job.id, "<job>").replace(reference, REF) for part in effect) for effect in disk.trace]
    assert jobs.get(job.id).state == "done"
    return named


def test_a_preview_job_makes_exactly_these_effects_in_this_order(tmp_path):
    trace = preview_life(tmp_path)
    assert trace == PREVIEW_LIFE
    assert sum(effect[0].startswith("sync_") for effect in trace) == 9


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS needs a full flush to reach stable storage")
def test_a_job_store_flush_is_a_full_flush_of_the_drive_on_this_file_system(tmp_path, monkeypatch):
    flushed: list[int] = []
    real = durable.fcntl.fcntl

    def full_flush(fd: int, command: int, *args: object) -> object:
        if command == fcntl.F_FULLFSYNC:
            flushed.append(fd)
        return real(fd, command, *args)

    seed_voice(tmp_path / "library")
    jobs = runner(tmp_path, FakeEngine())
    monkeypatch.setattr(durable, "_sync", REAL_FLUSH)
    monkeypatch.setattr(durable.fcntl, "fcntl", full_flush)
    job = jobs.submit(PreviewJob(voice_ids=("test_voice",), text="One."), client_key="one")
    drain(jobs)
    assert jobs.get(job.id).state == "done"
    assert len(flushed) == sum(effect[0].startswith("sync_") for effect in PREVIEW_LIFE)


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
