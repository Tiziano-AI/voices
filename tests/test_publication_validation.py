"""Recovery acts only on what it has validated: a record that reads whole and consistent, and staged objects that are
the ones that record names as its own.

Each case starts from a real publication killed at one effect, then changes its record or what it staged the way
damage, another program or a person could. Recovery must leave every file it finds exactly as it was, the record
included, and name that record; nothing outside the root (``bait``) is ever reached.
"""

import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from fakes.crashing_disk import disk_state
from publication_scenarios import PUBLICATION_ID, RENDER_TIMESTAMP, VOICE_ID, crashed_before

from voices.domain.errors import PublicationRecoveryError
from voices.store import publication, publication_render
from voices.store.publication import RecoveredPublication
from voices.store.publication_journal import payload_digest

P = PUBLICATION_ID
NAME = f"{RENDER_TIMESTAMP}__hello-from-the-publication-test"
FOREIGN = b"saved by another writer"
UNREADABLE = "the record of an unfinished save"
Entry = dict[str, Any]

RENDER_COMMITTED = ("render", ("link", VOICE_ID, f".{P}.wav", f"{NAME}.wav"))
VOICE_COMMITTED = ("new_voice", ("rename", "library", f".{P}.voice", VOICE_ID))
OVERWRITE_COMMITTED = ("overwrite", ("rename", "library", VOICE_ID, f".{P}.retired"))
DELETE_COMMITTED = ("delete", ("rename", "library", VOICE_ID, f".{P}.deleted"))


@pytest.fixture(autouse=True)
def fixed_render_time(monkeypatch):
    monkeypatch.setattr(publication_render, "utc_now_compact", lambda: RENDER_TIMESTAMP)


def crashed(crash: tuple[str, tuple[str, ...]], tmp_path: Path) -> Path:
    return crashed_before(crash[0], tmp_path, crash[1])


def record_of(root: Path) -> Path:
    return root / ".publications" / f"{P}.json"


def rewrite(root: Path, change: Callable[[Entry], object]) -> None:
    """Change the crashed publication's record in place, as a person with an editor could."""
    entry = json.loads(record_of(root).read_bytes())
    change(entry)
    record_of(root).write_text(json.dumps(entry, indent=2))


def left_alone(base: Path, root: Path, *, says: str) -> str:
    """Recovery changes nothing anywhere under ``base`` and names the record it left, saying ``says``; return what it
    says."""
    before = disk_state(base)
    recovered, left = publication.recover_each(root)
    assert recovered == []
    assert [item.record for item in left] == [record_of(root)]
    assert says in left[0].text
    with pytest.raises(PublicationRecoveryError, match=str(record_of(root))):
        publication.recover(root)
    assert disk_state(base) == before
    return left[0].text


def bait(tmp_path: Path) -> Path:
    """A folder outside every root, holding a file a hostile name points at."""
    (tmp_path / "bait").mkdir()
    (tmp_path / "bait" / "keep.txt").write_bytes(FOREIGN)
    return tmp_path / "bait"


def renamed_render(entry: Entry, voice_id: str) -> None:
    """Point a render at another voice consistently: its draft and digest agree, its staged files are not there."""
    entry["voice_id"] = entry["draft"]["voice_id"] = voice_id
    entry["payload_sha256"] = payload_digest("render", draft=entry["draft"], wav_sha256=entry["wav_sha256"])


def renamed_save(entry: Entry, voice_id: str) -> None:
    entry["voice_id"] = entry["voice"]["id"] = voice_id
    entry["payload_sha256"] = payload_digest(
        "voice", voice=entry["voice"], wav_sha256=entry["voice"]["reference_sha256"], overwrite=entry["overwrite"]
    )


def unasked_replacement(entry: Entry) -> None:
    entry["overwrite"] = False
    renamed_save(entry, entry["voice_id"])


HOSTILE: list[tuple[str, tuple[str, str, tuple[str, ...]], Callable[[Entry], object], str]] = [
    ("render voice_id climbs out", RENDER_COMMITTED, lambda e: e.update(voice_id="../../bait"), "is not one voice id"),
    ("render voice_id is absolute", RENDER_COMMITTED, lambda e: e.update(voice_id="/tmp"), "is not one voice id"),
    ("render voice_id has a slash", RENDER_COMMITTED, lambda e: e.update(voice_id="test_voice/x"), "voice id"),
    (
        "render wav climbs out",
        RENDER_COMMITTED,
        lambda e: e.update(wav="../../../bait/keep.wav", sidecar="../../../bait/keep.json"),
        "wav is not a render's WAV name",
    ),
    ("render wav is absolute", RENDER_COMMITTED, lambda e: e.update(wav="/tmp/x.wav"), "render's WAV name"),
    ("render wav is in a subfolder", RENDER_COMMITTED, lambda e: e.update(wav=f"x/{NAME}.wav"), "render's WAV name"),
    (
        "render sidecar names another render",
        RENDER_COMMITTED,
        lambda e: e.update(sidecar=f"{RENDER_TIMESTAMP}__an-earlier-take.json"),
        "sidecar does not pair with wav",
    ),
    ("render of another voice", RENDER_COMMITTED, lambda e: e.update(voice_id="other_voice"), "its draft speaks"),
    (
        "render of another voice with its staged files dropped",
        RENDER_COMMITTED,
        lambda e: (renamed_render(e, "other_voice"), e.update(staged_wav=None, staged_sidecar=None)),
        "staged identities missing",
    ),
    ("render digest left stale", RENDER_COMMITTED, lambda e: e.update(wav_sha256="0" * 64), "payload_sha256"),
    ("render said to be cleaning", RENDER_COMMITTED, lambda e: e.update(state="cleaning"), "never cleaning"),
    ("render said to be refused", RENDER_COMMITTED, lambda e: e.update(state="refused"), "never cleaning or refused"),
    ("record of another id", RENDER_COMMITTED, lambda e: e.update(publication_id="job-8.2"), "another publication"),
    ("record with an unknown field", RENDER_COMMITTED, lambda e: e.update(extra=1), "extra"),
    ("save climbs out", VOICE_COMMITTED, lambda e: e.update(voice_id="../../bait"), "is not one voice id"),
    ("save of another voice", VOICE_COMMITTED, lambda e: e.update(voice_id="other_voice"), "id of the voice it saves"),
    (
        "save renamed without its digest",
        VOICE_COMMITTED,
        lambda e: (e.update(voice_id="other_voice"), e["voice"].update(id="other_voice")),
        "payload_sha256",
    ),
    ("save lost its staged identity", VOICE_COMMITTED, lambda e: e.update(staged=None), "staged voice's identity"),
    ("save replacing unasked", OVERWRITE_COMMITTED, unasked_replacement, "replaces nothing"),
    (
        "save whose staged voice is the one it replaces",
        OVERWRITE_COMMITTED,
        lambda e: e.update(staged=e["replaced"]),
        "the staged voice is the one it replaces",
    ),
    ("delete climbs out", DELETE_COMMITTED, lambda e: e.update(voice_id="../../bait"), "is not one voice id"),
    ("delete of another voice", DELETE_COMMITTED, lambda e: e.update(voice_id="other_voice"), "payload_sha256"),
    ("delete said to be staging", DELETE_COMMITTED, lambda e: e.update(state="staging"), "never stages"),
    ("delete said to be refused", DELETE_COMMITTED, lambda e: e.update(state="refused"), "is never refused"),
    ("delete of no generation", DELETE_COMMITTED, lambda e: e.update(generation="G" * 64), "generation is not"),
]


@pytest.mark.parametrize(("case", "crash", "change", "says"), HOSTILE, ids=[case[0] for case in HOSTILE])
def test_a_record_that_does_not_read_consistent_is_named_and_nothing_is_touched(case, crash, change, says, tmp_path):
    name, effect = crash
    bait(tmp_path)
    root = crashed_before(name, tmp_path, effect)
    rewrite(root, change)
    assert UNREADABLE in left_alone(tmp_path, root, says=says)


def test_a_consistent_render_record_naming_another_voice_finds_nothing_of_its_own_there_and_changes_nothing(tmp_path):
    root = crashed(RENDER_COMMITTED, tmp_path)
    (root / "other_voice").mkdir()
    (root / "other_voice" / f"{NAME}.wav").write_bytes(FOREIGN)
    rewrite(root, lambda entry: renamed_render(entry, "other_voice"))
    left_alone(tmp_path, root, says=f"{NAME}.wav is taken by a file this publication did not write")


def test_a_consistent_delete_record_naming_another_voice_leaves_that_voice_alone(tmp_path):
    root = crashed(DELETE_COMMITTED, tmp_path)
    other = disk_state(root / "other_voice")

    def renamed(entry: Entry) -> None:
        digest = payload_digest("delete", voice_id="other_voice", generation=entry["generation"])
        entry.update(voice_id="other_voice", payload_sha256=digest)

    rewrite(root, renamed)
    assert publication.recover(root) == [RecoveredPublication(P, "delete", "finished")]
    assert disk_state(root / "other_voice") == other  # Its folder is not the one the record recorded.
    assert (root / VOICE_ID / "voice.json").exists()


@pytest.mark.parametrize(
    ("damage", "says"),
    [
        ("oversized", "larger than any record"),
        ("symlink", "is not a regular file"),
        ("directory", "is not a regular file"),
    ],
)
def test_a_record_that_is_not_one_file_voices_wrote_is_named_and_nothing_is_touched(damage, says, tmp_path):
    root = crashed(DELETE_COMMITTED, tmp_path)
    record = record_of(root)
    if damage == "oversized":
        record.write_bytes(record.read_bytes() + b" " * (1024 * 1024))
    elif damage == "symlink":
        copy = tmp_path / "copy.json"
        copy.write_bytes(record.read_bytes())
        record.unlink()
        record.symlink_to(copy)
    else:
        record.unlink()
        record.mkdir()
    left_alone(tmp_path, root, says=says)


def swap(path: Path, kept: Path, *, data: bytes = b"") -> None:
    """Put another object at ``path``, keeping the original alive elsewhere so its inode cannot be reused."""
    path.rename(kept)
    if kept.is_dir():
        path.mkdir()
    else:
        path.write_bytes(data)


@pytest.mark.parametrize(
    ("name", "effect", "staged"),
    [
        ("render", ("fill_file", VOICE_ID, f".{P}.wav"), f"{VOICE_ID}/.{P}.wav"),
        ("new_voice", ("write_file", f".{P}.voice", "reference.wav"), f".{P}.voice"),
    ],
)
def test_a_staged_object_swapped_for_another_is_left_alone_however_empty(name, effect, staged, tmp_path):
    root = crashed_before(name, tmp_path, effect)
    swap(root / staged, tmp_path / "kept")
    left_alone(tmp_path, root, says="holds something it did not write")


@pytest.mark.parametrize(
    ("name", "effect", "occurrence", "staged"),
    [
        ("render", ("write_file", VOICE_ID, f".{P}.json"), 1, f"{VOICE_ID}/.{P}.wav"),
        ("new_voice", ("write_file", ".publications", f".{P}.tmp", "staging"), 2, f".{P}.voice"),
    ],
)
def test_a_staged_object_made_before_its_record_named_it_is_removed_only_while_empty(
    name, effect, occurrence, staged, tmp_path
):
    root = crashed_before(name, tmp_path, effect, occurrence=occurrence)
    target = root / staged
    if target.is_dir():
        (target / "notes.txt").write_bytes(FOREIGN)
    else:
        target.write_bytes(FOREIGN)
    left_alone(tmp_path, root, says="holds something it did not write")

    if target.is_dir():
        (target / "notes.txt").unlink()
    else:
        target.write_bytes(b"")
    kind = "render" if name == "render" else "voice"
    assert publication.recover(root) == [RecoveredPublication(P, kind, "rolled_back")]
    assert not os.path.lexists(target)
    assert not record_of(root).exists()


def test_a_staged_voice_holding_a_file_a_save_never_writes_is_left_alone(tmp_path):
    root = crashed_before("new_voice", tmp_path, ("write_file", f".{P}.voice", "voice.json"))
    (root / f".{P}.voice" / "notes.txt").write_bytes(FOREIGN)
    left_alone(tmp_path, root, says="holds something it did not write")


def test_a_committed_save_undone_because_its_name_was_taken_keeps_a_foreign_file_in_its_staged_voice(tmp_path):
    root = crashed(VOICE_COMMITTED, tmp_path)
    (root / VOICE_ID).mkdir()
    (root / VOICE_ID / "voice.json").write_bytes(FOREIGN)
    (root / f".{P}.voice" / "notes.txt").write_bytes(FOREIGN)
    left_alone(tmp_path, root, says="holds something it did not write")
