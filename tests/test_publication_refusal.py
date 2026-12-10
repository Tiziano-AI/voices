"""A save refused because the voice it was to replace changed after it committed stays refused for good.

Each case stops an overwrite just after it committed, lets another writer (an older Voices, Finder, a sync tool) put
a newer voice at that id, and has some code run recovery. Whatever ran it, and however often the id is repeated after,
the newer voice keeps every byte, and the refusal stays recorded until its caller forgets it.
"""

import json
from collections.abc import Callable
from pathlib import Path

import pytest
from fakes.crashing_disk import disk_state
from helpers import make_design_draft, save_voice
from publication_scenarios import PUBLICATION_ID, SCENARIOS, VOICE_ID, crashed_before

from voices.domain.errors import PublicationConflictError, VoiceAlreadyExistsError
from voices.store import publication, publication_library
from voices.store.publication import RecoveredPublication
from voices.store.publication_journal import Journal, VoiceEntry

P = PUBLICATION_ID
SCENARIO = {scenario.name: scenario for scenario in SCENARIOS}
OVERWRITE_COMMITTED = ("rename", "library", VOICE_ID, f".{P}.retired")
NEWER = b"the newer voice another writer saved"
REFUSED = "changed while it was being saved, so nothing was saved, and this save will not be tried again"


class Killed(BaseException):
    """The process died here; no handler of the publication sees it."""


def killed_removing(journal: Journal, entry: VoiceEntry, *, remove: bool = True) -> None:
    """Check a staged voice as recovery does, then die where it would start removing it."""
    real_remove_staged(journal, entry, remove=False)
    if remove:
        raise Killed


real_remove_staged = publication_library._remove_staged


def newer_voice_saved(root: Path, moved_to: Path) -> dict[str, bytes]:
    """Move the voice an overwrite was told to replace away (alive, so no inode is reused) and put a newer one at its
    id, as a writer outside the journal would; return the newer voice's files."""
    (root / VOICE_ID).rename(moved_to)
    (root / VOICE_ID).mkdir()
    (root / VOICE_ID / "voice.json").write_bytes(NEWER)
    return disk_state(root / VOICE_ID)


def record(root: Path) -> dict[str, object] | None:
    path = root / ".publications" / f"{P}.json"
    return json.loads(path.read_bytes()) if path.exists() else None


def repeat(root: Path) -> object:
    return SCENARIO["overwrite"].act(root.parent, True)


def recovery_on_its_own(root: Path) -> None:
    assert publication.recover(root) == [RecoveredPublication(P, "voice", "refused")]


def an_unrelated_save(root: Path) -> None:
    save_voice(root, make_design_draft("unrelated_voice"))


def the_repeat_itself(root: Path) -> None:
    with pytest.raises(PublicationConflictError, match=REFUSED):
        repeat(root)


@pytest.mark.parametrize("trigger", [recovery_on_its_own, an_unrelated_save, the_repeat_itself])
def test_a_refused_overwrite_answers_every_repeat_with_its_refusal_until_its_caller_forgets_it(
    trigger: Callable[[Path], None], tmp_path
):
    root = crashed_before("overwrite", tmp_path, OVERWRITE_COMMITTED, keep_receipt=True)
    newer = newer_voice_saved(root, tmp_path / "moved-away")

    trigger(root)
    for _ in range(2):
        with pytest.raises(PublicationConflictError, match=REFUSED):
            repeat(root)
        assert publication.recover(root) == []  # Settled: nothing left to recover, nothing reported again.
    assert disk_state(root / VOICE_ID) == newer
    assert not (root / f".{P}.voice").exists() and not (root / f".{P}.retired").exists()
    found = publication.receipt(root, P)
    assert found is not None and (found.state, found.kind, found.voice_id) == ("refused", "voice", VOICE_ID)
    assert publication.published(root, P) is False

    publication.forget(root, P)
    assert record(root) is None
    assert disk_state(root / VOICE_ID) == newer


def test_a_refusal_its_caller_keeps_no_receipt_for_leaves_no_record(tmp_path):
    root = crashed_before("overwrite", tmp_path, OVERWRITE_COMMITTED)
    newer = newer_voice_saved(root, tmp_path / "moved-away")

    recovery_on_its_own(root)
    assert record(root) is None
    assert not (root / f".{P}.voice").exists()
    assert disk_state(root / VOICE_ID) == newer


def test_a_new_voice_whose_id_was_taken_after_it_committed_is_refused_as_already_existing(tmp_path):
    root = crashed_before("new_voice", tmp_path, ("rename", "library", f".{P}.voice", VOICE_ID), keep_receipt=True)
    (root / VOICE_ID).mkdir()
    (root / VOICE_ID / "voice.json").write_bytes(NEWER)

    assert publication.recover(root) == [RecoveredPublication(P, "voice", "refused")]
    with pytest.raises(VoiceAlreadyExistsError):
        SCENARIO["new_voice"].act(root.parent, True)
    assert (record(root) or {}).get("state") == "refused"
    assert (root / VOICE_ID / "voice.json").read_bytes() == NEWER


@pytest.mark.parametrize("keep_receipt", [True, False])
def test_a_stop_after_the_refusal_is_recorded_keeps_it_and_the_next_recovery_removes_the_staged_voice(
    keep_receipt, tmp_path, monkeypatch
):
    root = crashed_before("overwrite", tmp_path, OVERWRITE_COMMITTED, keep_receipt=keep_receipt)
    newer = newer_voice_saved(root, tmp_path / "moved-away")
    with monkeypatch.context() as patch, pytest.raises(Killed):
        patch.setattr(publication_library, "_remove_staged", killed_removing)
        publication.recover(root)
    assert (record(root) or {}).get("state") == "refused"
    assert (root / f".{P}.voice").is_dir()

    assert publication.recover(root) == []  # It was refused before this start; only its staged voice is left.
    assert not (root / f".{P}.voice").exists()
    assert (record(root) is not None) is keep_receipt
    if keep_receipt:
        with pytest.raises(PublicationConflictError, match=REFUSED):
            repeat(root)
    assert disk_state(root / VOICE_ID) == newer


def test_its_owner_going_drops_a_refused_receipt_and_nothing_else(tmp_path):
    root = crashed_before("overwrite", tmp_path, OVERWRITE_COMMITTED, keep_receipt=True)
    newer = newer_voice_saved(root, tmp_path / "moved-away")
    recovery_on_its_own(root)

    publication.release(root, P.split(".")[0])
    assert record(root) is None
    assert disk_state(root / VOICE_ID) == newer
