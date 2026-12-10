from unittest.mock import patch

import numpy as np
import pytest
from fakes.engine import FAKE_TRANSCRIPT, FakeEngine

from voices.catalog import MAC
from voices.domain.create_contracts import CloneReviewRequest
from voices.domain.errors import AudioConversionError, InvalidInputError
from voices.workflow.clone_voice import (
    decode_upload_take,
    prepare_clone_review,
    transcribe_clone_audio,
    upload_decoded_max_bytes,
)

NO_STT = FakeEngine.refusing("a supplied transcript needs no speech recognition")


@patch("voices.workflow.clone_voice.convert_to_reference_audio", return_value=np.zeros(24000, dtype=np.float32))
def test_prepare_clone_review_uses_supplied_transcript_without_stt(mock_convert, tmp_path):
    review = prepare_clone_review(
        audio_path=tmp_path / "source.wav",
        library=tmp_path / "voices",
        request=CloneReviewRequest(
            language="English",
            review_policy="import",
            transcript="Approved transcript.",
            fallback_name="Stage Voice",
        ),
        engine=NO_STT,
    )

    assert review.draft.transcript == "Approved transcript."
    assert review.draft.duration_seconds == 1.0
    assert review.suggested_voice_id == "stage-voice"
    mock_convert.assert_called_once_with(tmp_path / "source.wav", 24000)


@patch("voices.workflow.clone_voice.convert_to_reference_audio", return_value=np.array([], dtype=np.float32))
def test_prepare_clone_review_rejects_empty_decoded_audio(mock_convert, tmp_path):
    with pytest.raises(AudioConversionError, match="no decodable samples"):
        prepare_clone_review(
            audio_path=tmp_path / "source.wav",
            library=tmp_path / "voices",
            request=CloneReviewRequest(
                language="English",
                review_policy="import",
                transcript="Approved transcript.",
                fallback_name="Stage Voice",
            ),
            engine=NO_STT,
        )

    mock_convert.assert_called_once_with(tmp_path / "source.wav", 24000)


@patch("voices.workflow.clone_voice.convert_to_reference_audio", return_value=np.zeros(2400, dtype=np.float32))
def test_prepare_clone_review_rejects_short_free_record_before_stt(mock_convert, tmp_path):
    engine = FakeEngine.refusing("a short take never reaches speech recognition")
    with pytest.raises(InvalidInputError, match="at least 3s"):
        prepare_clone_review(
            audio_path=tmp_path / "source.wav",
            library=tmp_path / "voices",
            request=CloneReviewRequest(
                language="English",
                review_policy="record_free",
                fallback_name="Stage Voice",
            ),
            engine=engine,
        )

    mock_convert.assert_called_once_with(tmp_path / "source.wav", 24000)
    assert engine.calls == []


@patch("voices.workflow.clone_voice.convert_to_reference_audio", return_value=np.zeros(32000, dtype=np.float32))
def test_clone_transcription_recognizes_the_16k_decode_with_the_homes_pinned_asr(mock_convert, tmp_path):
    engine = FakeEngine()
    draft = transcribe_clone_audio(audio_path=tmp_path / "take.wav", language="Italian", engine=engine)

    mock_convert.assert_called_once_with(tmp_path / "take.wav", 16000)
    [call] = engine.arguments("recognize")
    assert call["audio16k"] is mock_convert.return_value
    assert (call["language"], call["revision"]) == ("Italian", MAC.pins["asr"].revision)
    assert (draft.transcript, draft.language, draft.duration_seconds) == (FAKE_TRANSCRIPT, "Italian", 2.0)


def test_an_upload_is_kept_only_as_its_bounded_decode(tmp_path):
    """The untrusted bytes reach only the bounded decoder; the take a review keeps is its normalized WAV."""
    upload = tmp_path / "upload"

    def decode(_source, destination, **_limits):
        destination.write_bytes(b"RIFF normalized")
        return 2.0

    with patch("voices.workflow.clone_voice.normalize_upload_audio", side_effect=decode) as normalize:
        take = decode_upload_take(upload=upload, workdir=tmp_path, review_policy="import")

    normalize.assert_called_once_with(
        upload, tmp_path / "normalized.wav", sample_rate=24000, max_seconds=600.0, timeout_seconds=60.0
    )
    assert (take.wav, take.duration_seconds) == (b"RIFF normalized", 2.0)


def test_a_free_recording_upload_shorter_than_the_minimum_is_refused_at_decode(tmp_path):
    with (
        patch("voices.workflow.clone_voice.normalize_upload_audio", return_value=2.0),
        pytest.raises(InvalidInputError, match="at least 3s"),
    ):
        decode_upload_take(upload=tmp_path / "upload", workdir=tmp_path, review_policy="record_free")


def test_the_studio_reserves_the_largest_decoded_upload():
    """600 s plus the overrun second of mono 16-bit 24 kHz audio, plus header room."""
    assert upload_decoded_max_bytes() == 601 * 24000 * 2 + 1024 * 1024
