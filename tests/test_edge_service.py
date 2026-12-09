from threading import Event, Thread
from unittest.mock import patch

import pytest
from fakes.engine import FakeEngine
from helpers import MOCK_AUDIO, seed_clone_voice

from voices.domain.contracts import DesignPromptInput
from voices.domain.errors import VoiceAlreadyExistsError, VoiceNotFoundError
from voices.edge.contracts import BatchDesignForm, CloneSaveRequest
from voices.edge.service import LoadedBatchDesign, StudioContext, dry_run_batch_design, save_clone_from_review
from voices.edge.storage import StudioAssetStore


def test_review_token_allows_only_one_concurrent_save(tmp_path):
    library = tmp_path / "voices"
    engine = FakeEngine()
    context = StudioContext(
        library=library,
        out_dir=tmp_path / "outputs",
        asset_store=StudioAssetStore(tmp_path / "studio"),
        engine=engine,
    )
    review_session = context.asset_store.save_review_audio(MOCK_AUDIO, "English", "stage-voice")
    clone_started = Event()
    release_clone = Event()
    outcomes: list[str] = []

    def blocked_clone_reference_voice(
        *,
        voice_id: str,
        name: str | None,
        audio_path,
        transcript: str,
        language: str,
        library,
        overwrite: bool,
        engine,
    ):
        assert engine is context.engine
        del name, audio_path, transcript, language, overwrite
        clone_started.set()
        assert release_clone.wait(5)
        return seed_clone_voice(library, voice_id)

    def save_voice(request: CloneSaveRequest) -> None:
        try:
            detail = save_clone_from_review(context, request)
        except VoiceNotFoundError:
            outcomes.append("missing")
            return
        outcomes.append(f"ok:{detail.record.id}")

    first_request = CloneSaveRequest(
        review_token=review_session.review_token,
        voice_id="voice_a",
        name="Voice A",
        transcript="Approved transcript.",
        overwrite=False,
    )
    second_request = CloneSaveRequest(
        review_token=review_session.review_token,
        voice_id="voice_b",
        name="Voice B",
        transcript="Approved transcript.",
        overwrite=False,
    )

    with patch("voices.edge.service.clone_reference_voice", side_effect=blocked_clone_reference_voice):
        first_thread = Thread(target=save_voice, args=(first_request,))
        first_thread.start()
        assert clone_started.wait(5)

        second_thread = Thread(target=save_voice, args=(second_request,))
        second_thread.start()
        second_thread.join()

        release_clone.set()
        first_thread.join()

    assert sorted(outcomes) == ["missing", "ok:voice_a"]
    assert (library / "voice_a" / "voice.json").exists()
    assert not (library / "voice_b").exists()


def test_failed_clone_save_releases_review_claim(tmp_path):
    library = tmp_path / "voices"
    engine = FakeEngine()
    context = StudioContext(
        library=library,
        out_dir=tmp_path / "outputs",
        asset_store=StudioAssetStore(tmp_path / "studio"),
        engine=engine,
    )
    review_session = context.asset_store.save_review_audio(MOCK_AUDIO, "English", "stage-voice")
    call_count = 0

    def flaky_clone_reference_voice(
        *,
        voice_id: str,
        name: str | None,
        audio_path,
        transcript: str,
        language: str,
        library,
        overwrite: bool,
        engine,
    ):
        assert engine is context.engine
        nonlocal call_count
        del name, audio_path, transcript, language, overwrite
        call_count += 1
        if call_count == 1:
            raise VoiceAlreadyExistsError("occupied")
        return seed_clone_voice(library, voice_id)

    with patch("voices.edge.service.clone_reference_voice", side_effect=flaky_clone_reference_voice):
        with pytest.raises(VoiceAlreadyExistsError, match="occupied"):
            save_clone_from_review(
                context,
                CloneSaveRequest(
                    review_token=review_session.review_token,
                    voice_id="occupied",
                    name="Occupied",
                    transcript="Approved transcript.",
                    overwrite=False,
                ),
            )

        detail = save_clone_from_review(
            context,
            CloneSaveRequest(
                review_token=review_session.review_token,
                voice_id="recovered_voice",
                name="Recovered Voice",
                transcript="Approved transcript.",
                overwrite=False,
            ),
        )

    assert detail.record.id == "recovered_voice"
    assert (library / "recovered_voice" / "voice.json").exists()


def test_batch_dry_run_shows_the_reference_line_each_row_would_design_with(tmp_path):
    prompts = [
        DesignPromptInput(id="own_line", instruct="A ferry deckhand calling boarding.", text="Cars board first."),
        DesignPromptInput(id="shared_line", instruct="A bookseller recommending one novel."),
    ]

    context = StudioContext(
        library=tmp_path / "voices",
        out_dir=tmp_path / "outputs",
        asset_store=StudioAssetStore(tmp_path / "studio"),
        engine=FakeEngine.refusing("a dry run generates nothing"),
    )

    shared_form = BatchDesignForm(text="Shared line.")
    shared = dry_run_batch_design(context, LoadedBatchDesign(prompts=prompts, form=shared_form))
    unset = dry_run_batch_design(context, LoadedBatchDesign(prompts=prompts, form=BatchDesignForm()))

    assert [(row.detail, row.reference_text) for row in shared.rows] == [
        ("A ferry deckhand calling boarding.", "Cars board first."),
        ("A bookseller recommending one novel.", "Shared line."),
    ]
    assert [row.reference_text for row in unset.rows] == ["Cars board first.", None]


def test_batch_dry_run_shows_the_language_each_row_would_design_in(tmp_path):
    prompts = [
        DesignPromptInput(id="own_language", instruct="A ferry deckhand calling boarding.", language="Italian"),
        DesignPromptInput(id="batch_language", instruct="A bookseller recommending one novel."),
    ]

    context = StudioContext(
        library=tmp_path / "voices",
        out_dir=tmp_path / "outputs",
        asset_store=StudioAssetStore(tmp_path / "studio"),
        engine=FakeEngine.refusing("a dry run generates nothing"),
    )

    result = dry_run_batch_design(context, LoadedBatchDesign(prompts=prompts, form=BatchDesignForm(language="German")))

    assert [(row.voice_id, row.language) for row in result.rows] == [
        ("own_language", "Italian"),
        ("batch_language", "German"),
    ]
