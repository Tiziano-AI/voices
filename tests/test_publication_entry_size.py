"""A save whose journal entry Voices could not read back is refused before anything of it is written.

The journal reads no entry past ``MAX_ENTRY_BYTES``, so an entry that could grow past it in any later state (its
staged and replaced files' identities, the render's final name) is refused before the journal is opened, in plain
words, leaving its root as it was: no entry, nothing staged, and the next save there unblocked.
"""

from pathlib import Path

import pytest
from fakes.engine import FakeEngine
from helpers import MOCK_AUDIO, make_design_draft, seed_voice
from job_scenarios import drain, runner
from publication_scenarios import render_draft

from voices.domain.errors import InvalidInputError
from voices.jobs.stages import DesignJob, DesignRow
from voices.store import publication
from voices.store.library_store import encode_wav, finalize_voice_record, list_voice_records
from voices.store.output_store import list_output_artifacts
from voices.store.publication_journal import MAX_ENTRY_BYTES

WAV = encode_wav(MOCK_AUDIO, 24_000)
LONG = "N" * MAX_ENTRY_BYTES
TOO_LARGE = "This save is too large for Voices to keep a record of it"


def everything(root: Path) -> list[str]:
    return sorted(str(path.relative_to(root)) for path in root.rglob("*")) if root.exists() else []


def save(library: Path, voice_id: str, name: str = "Voice") -> object:
    record = finalize_voice_record(make_design_draft(voice_id, name=name), WAV)
    return publication.publish_voice(library, record, WAV, overwrite=False, publication_id=voice_id, keep_receipt=True)


def test_large_journal_entry_refused(tmp_path):
    """The cold read's case: a voice with a long name, whose entry would pass what the journal reads back."""
    library = tmp_path / "library"
    seed_voice(library, "kept_voice")
    before = everything(library)

    with pytest.raises(InvalidInputError, match=TOO_LARGE):
        save(library, "big_voice", name=LONG)
    assert everything(library) == before, "No journal entry, lock or staged file was made."

    save(library, "next_voice")
    assert [record.id for record in list_voice_records(library)] == ["kept_voice", "next_voice"]
    assert publication.recover_each(library)[1] == [], "Nothing is left that blocks the root."


def test_a_render_whose_entry_would_pass_the_bound_is_refused_before_its_first_effect(tmp_path):
    outputs = tmp_path / "outputs"
    with pytest.raises(InvalidInputError, match=TOO_LARGE):
        publication.publish_render(outputs, render_draft(LONG), WAV, publication_id="big")
    assert everything(outputs) == []

    publication.publish_render(outputs, render_draft(), WAV, publication_id="small", keep_receipt=True)
    assert len(list_output_artifacts(outputs, "test_voice")) == 1
    assert publication.recover_each(outputs)[1] == []


def test_a_design_job_whose_voice_is_too_large_to_record_fails_and_the_library_saves_the_next(tmp_path):
    """The size the listener lets a design request reach: the stage fails in plain words; nothing is kept."""
    jobs = runner(tmp_path, FakeEngine())
    row = DesignRow(voice_id="big_voice", name=LONG, instruct="Calm.", text="Hello there.", language="English")
    big = jobs.submit(DesignJob(rows=(row,)), client_key="big")
    drain(jobs)
    library = tmp_path / "library"
    left = everything(library)

    small = jobs.submit(
        DesignJob(rows=(row.model_copy(update={"voice_id": "next_voice", "name": "Next"}),)), client_key="n"
    )
    drain(jobs)

    ended = jobs.get(big.id)
    error = ended.stages[0].error
    assert (ended.state, ended.stages[0].state) == ("failed", "failed")
    assert error is not None and TOO_LARGE in error.message
    assert left == [], "No journal entry or staged voice was made."
    assert jobs.get(small.id).state == "done"
    assert [record.id for record in list_voice_records(library)] == ["next_voice"]
