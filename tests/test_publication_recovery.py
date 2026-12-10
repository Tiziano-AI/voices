"""Recovery fails closed: it finishes or undoes only what its own publication wrote, and refuses everything else.

"Another writer" here is anything that changes a library or output folder without its journal: an older Voices
version, a person in Finder, a sync tool. Each test stops a publication at one effect, lets that writer act, and
checks that recovery leaves the writer's work exactly as it found it.
"""

from pathlib import Path

import pytest
from fakes.crashing_disk import disk_state
from helpers import make_design_draft
from publication_scenarios import (
    NEW_AUDIO,
    PUBLICATION_ID,
    RENDER_TIMESTAMP,
    SCENARIOS,
    VOICE_ID,
    crashed_before,
    prepared_generation,
    render_draft,
)

from voices.domain.errors import PublicationConflictError, PublicationRecoveryError, VoiceAlreadyExistsError
from voices.store import publication, publication_library, publication_render
from voices.store.library_store import encode_wav, finalize_voice_record
from voices.store.output_store import list_output_artifacts
from voices.store.publication import RecoveredPublication

P = PUBLICATION_ID
NAME = f"{RENDER_TIMESTAMP}__hello-from-the-publication-test"
SCENARIO = {scenario.name: scenario for scenario in SCENARIOS}
FOREIGN = b"saved by another writer"


@pytest.fixture(autouse=True)
def fixed_render_time(monkeypatch):
    monkeypatch.setattr(publication_render, "utc_now_compact", lambda: RENDER_TIMESTAMP)


def another_writer_saves(root: Path, moved_to: Path) -> None:
    """Put a different directory at the voice's name, keeping any old one alive elsewhere so no inode is reused."""
    if (root / VOICE_ID).exists():
        (root / VOICE_ID).rename(moved_to)
    (root / VOICE_ID).mkdir()
    (root / VOICE_ID / "voice.json").write_bytes(FOREIGN)


def visible(state: dict[str, bytes]) -> dict[str, bytes]:
    """Drop the journal and every staged or retired leftover: what remains once a publication is resolved."""
    return {name: data for name, data in state.items() if not name.startswith(".")}


def test_recovery_refuses_to_finish_a_render_whose_reserved_name_another_writer_took(tmp_path):
    root = crashed_before("render", tmp_path, ("link", VOICE_ID, f".{P}.wav", f"{NAME}.wav"))
    taken = root / VOICE_ID / f"{NAME}.wav"
    taken.write_bytes(FOREIGN)
    before = disk_state(root)
    with pytest.raises(PublicationRecoveryError, match=f"{NAME}.wav is taken by a file this publication did not"):
        publication.recover(root)
    with pytest.raises(PublicationRecoveryError):  # Nothing else publishes into this root until it is resolved.
        publication.publish_render(root, render_draft("The next take."), b"RIFF-next", publication_id="next")
    assert disk_state(root) == before
    taken.unlink()
    assert publication.recover(root) == [RecoveredPublication(P, "render", "finished")]
    assert f"{NAME}.json" in [artifact.sidecar_path.name for artifact in list_output_artifacts(root, VOICE_ID)]


def test_an_overwrite_cut_between_its_renames_leaves_alone_a_voice_another_writer_put_there(tmp_path):
    root = crashed_before("overwrite", tmp_path, ("rename", "library", f".{P}.voice", VOICE_ID))
    another_writer_saves(root, tmp_path / "moved-away")
    before = disk_state(root)
    with pytest.raises(PublicationRecoveryError, match="holds another entry while the voice it replaced waits"):
        publication.recover(root)
    assert disk_state(root) == before
    (root / VOICE_ID / "voice.json").unlink()
    (root / VOICE_ID).rmdir()
    assert publication.recover(root) == [RecoveredPublication(P, "voice", "finished")]
    state = disk_state(root)
    assert state == visible(state), "the replaced voice and the journal entry are gone"
    assert b"The replacement voice." in state[f"{VOICE_ID}/voice.json"]


def test_a_new_voice_whose_name_another_writer_took_before_it_was_installed_is_undone(tmp_path):
    root = crashed_before("new_voice", tmp_path, ("rename", "library", f".{P}.voice", VOICE_ID))
    another_writer_saves(root, tmp_path / "unused")
    before = disk_state(root)
    assert publication.recover(root) == [RecoveredPublication(P, "voice", "rolled_back")]
    assert disk_state(root) == visible(before)


@pytest.mark.parametrize(
    ("name", "refusal"), [("new_voice", VoiceAlreadyExistsError), ("overwrite", PublicationConflictError)]
)
def test_a_save_whose_target_changes_after_staging_is_undone_and_reported(name, refusal, tmp_path, monkeypatch):
    scenario = SCENARIO[name]
    scenario.prepare(tmp_path)
    root = scenario.root(tmp_path)
    begin_save = publication_library.begin_save

    def staged_then_another_writer_saves(*args, **kwargs):
        entry = begin_save(*args, **kwargs)
        another_writer_saves(root, tmp_path / "moved-away")
        return entry

    monkeypatch.setattr(publication_library, "begin_save", staged_then_another_writer_saves)
    with pytest.raises(refusal):
        scenario.act(tmp_path, False)
    state = disk_state(root)
    assert state == visible(state), "no staged voice and no journal entry are left behind"
    assert state[f"{VOICE_ID}/voice.json"] == FOREIGN


def test_a_repeated_overwrite_that_recovery_undid_is_refused_never_begun_again_over_the_new_voice(tmp_path):
    root = crashed_before("overwrite", tmp_path, ("rename", "library", VOICE_ID, f".{P}.retired"), keep_receipt=True)
    another_writer_saves(root, tmp_path / "moved-away")
    with pytest.raises(PublicationConflictError, match="changed while it was being saved, so nothing was saved"):
        SCENARIO["overwrite"].act(root.parent, True)
    state = disk_state(root)
    assert state == visible(state), "its staged voice and its record are gone"
    assert state[f"{VOICE_ID}/voice.json"] == FOREIGN


def test_a_delete_cut_short_leaves_alone_a_voice_that_replaced_the_one_it_was_asked_to_delete(tmp_path):
    root = crashed_before("delete", tmp_path, ("rename", "library", VOICE_ID, f".{P}.deleted"))
    another_writer_saves(root, tmp_path / "moved-away")
    before = disk_state(root)
    assert publication.recover(root) == [RecoveredPublication(P, "delete", "finished")]
    assert disk_state(root) == visible(before)
    assert (root / VOICE_ID / "voice.json").read_bytes() == FOREIGN


@pytest.mark.parametrize(
    ("name", "effect", "staged"),
    [
        ("render", ("write_file", VOICE_ID, f".{P}.wav"), f"{VOICE_ID}/.{P}.wav"),
        ("new_voice", ("make_directory", "library", f".{P}.voice"), f".{P}.voice"),
    ],
)
def test_recovery_refuses_to_remove_a_staged_name_holding_something_it_did_not_write(name, effect, staged, tmp_path):
    root = crashed_before(name, tmp_path, effect)
    precious = tmp_path / "precious"
    precious.mkdir()
    (precious / "keep.txt").write_bytes(FOREIGN)
    (root / staged).symlink_to(precious)
    before = disk_state(root)
    with pytest.raises(PublicationRecoveryError, match="holds something it did not write"):
        publication.recover(root)
    assert disk_state(root) == before
    assert (precious / "keep.txt").read_bytes() == FOREIGN


def test_recovery_leaves_a_journal_entry_it_cannot_read_and_publishes_nothing_past_it(tmp_path):
    SCENARIO["delete"].prepare(tmp_path)
    root = tmp_path / "library"
    (root / ".publications" / f"{P}.json").write_bytes(b"{not a journal entry")
    before = disk_state(root)
    with pytest.raises(PublicationRecoveryError, match="the record of an unfinished save"):
        publication.recover(root)
    with pytest.raises(PublicationRecoveryError):
        publication.delete_voice(root, VOICE_ID, generation=prepared_generation(), publication_id="next")
    assert disk_state(root) == before


def test_recovery_leaves_alone_names_in_the_journal_it_does_not_write(tmp_path):
    SCENARIO["delete"].prepare(tmp_path)
    root = tmp_path / "library"
    for name in ("NOTES.txt", "Job.json", ".Job.tmp", "job.json~"):
        (root / ".publications" / name).write_bytes(FOREIGN)
    before = disk_state(root)
    assert publication.recover(root) == []
    assert disk_state(root) == before


def test_recovery_creates_nothing_where_nothing_was_published(tmp_path):
    assert publication.recover(tmp_path / "missing") == []
    assert not (tmp_path / "missing").exists()
    (tmp_path / "empty").mkdir()
    assert publication.recover(tmp_path / "empty") == []
    assert list((tmp_path / "empty").iterdir()) == []


def test_a_publication_id_used_again_for_different_content_is_refused_and_changes_nothing(tmp_path):
    for name in ("new_voice", "render"):
        SCENARIO[name].prepare(tmp_path)
        SCENARIO[name].act(tmp_path, True)
    library, outputs = tmp_path / "library", tmp_path / "outputs"
    before = disk_state(tmp_path)
    wav = encode_wav(NEW_AUDIO, 24000)
    other = finalize_voice_record(make_design_draft(VOICE_ID, reference_text="Different words."), wav)
    with pytest.raises(PublicationConflictError, match="already used for different content"):
        publication.publish_voice(library, other, wav, overwrite=True, publication_id=P, keep_receipt=True)
    with pytest.raises(PublicationConflictError, match="already used for different content"):
        publication.delete_voice(library, VOICE_ID, generation=prepared_generation(), publication_id=P)
    with pytest.raises(PublicationConflictError, match="already used for different content"):
        publication.publish_render(outputs, render_draft("Different words."), wav, publication_id=P)
    assert disk_state(tmp_path) == before


def test_forget_refuses_an_unfinished_publication_and_drops_a_finished_receipt(tmp_path):
    root = crashed_before("overwrite", tmp_path, ("rename", "library", VOICE_ID, f".{P}.retired"), keep_receipt=True)
    receipt = root / ".publications" / f"{P}.json"
    with pytest.raises(PublicationRecoveryError, match="unfinished"):
        publication.forget(root, P)
    assert publication.recover(root) == [RecoveredPublication(P, "voice", "finished")]
    assert b'"state": "done"' in receipt.read_bytes()
    publication.forget(root, P)
    assert not receipt.exists()
