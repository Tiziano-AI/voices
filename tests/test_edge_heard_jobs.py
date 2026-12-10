"""The listener's routes a DGX Spark's command line uses besides the Studio's: recognition and alignment of a sent
clip as jobs, saving a reviewed take sent as a file, and reading the outputs. What a job would refuse is refused
before the upload is decoded; what a job keeps is the decoded clip, the file's name and the digest of its bytes."""

import hashlib
from pathlib import Path
from typing import Any
from unittest.mock import patch

from fakes.engine import FakeEngine
from fastapi.testclient import TestClient
from helpers import seed_voice
from spark_client_rig import PCM, wav_bytes
from studio_app import finished, studio_client

from voices.catalog import SPARK
from voices.store import publication
from voices.store.library_store import REFERENCE_AUDIO_NAME
from voices.store.output_store import list_output_artifacts

CLIP = wav_bytes()


def normalize(_source: Path, destination: Path, *, sample_rate: int, **_limits: object) -> float:
    destination.write_bytes(wav_bytes(PCM, sample_rate))
    return len(PCM) / sample_rate


def heard(client: TestClient, kind: str, **fields: str) -> tuple[int, dict[str, object]]:
    data = {"client_key": f"{kind}-1", "language": "English", **fields}
    response = client.post(f"/api/jobs/{kind}", files={"audio": ("my clip.wav", CLIP)}, data=data)
    return response.status_code, response.json()


def test_a_transcription_job_keeps_the_clips_name_and_digest_and_returns_the_macs_result_document(tmp_path: Path):
    revision = SPARK.pins["asr"].revision
    with (
        patch("voices.workflow.transcribe_speech.normalize_upload_audio", side_effect=normalize),
        studio_client(tmp_path, FakeEngine(SPARK)) as client,
    ):
        status, queued = heard(client, "transcribe", model_revision=revision)
        ended = finished(client, queued)

    assert status == 202 and ended["state"] == "done"
    result = ended["stages"][0]["transcription"]
    assert result["audio"]["path"] == "my clip.wav"  # The name only: the caller's path never reaches the service.
    assert result["audio"]["sha256"] == hashlib.sha256(CLIP).hexdigest()
    normalized = (PCM.astype("<f4") / 32767.0).astype("<f4").tobytes()
    assert result["audio"]["normalized_sha256"] == hashlib.sha256(normalized).hexdigest()
    assert (result["model_revision"], result["transcript"]) == (revision, "Fake recognized words.")


def test_what_the_job_would_refuse_is_refused_before_the_clip_is_decoded(tmp_path: Path):
    with (
        patch("voices.workflow.transcribe_speech.normalize_upload_audio") as decode,
        studio_client(tmp_path, FakeEngine(SPARK)) as client,
    ):
        other_pin = heard(client, "transcribe", model_revision="a" * 40)
        no_words = heard(client, "align", text="   ")
        large = client.post(
            "/api/jobs/align",
            files={"audio": ("clip.wav", CLIP)},
            data={"client_key": "big", "language": "English", "text": "x" * (256 * 1024 + 1)},
        )
        kept = client.get("/api/jobs").json()

    assert other_pin[0] == 400 and "only its pinned asr checkpoint" in str(other_pin[1]["detail"])
    assert no_words[0] == 400 and "Text" in str(no_words[1]["detail"])
    assert large.status_code == 400 and large.json()["detail"].startswith("Part exceeded maximum size of 256KB.")
    decode.assert_not_called()
    assert kept == []


def test_a_reviewed_take_sent_as_a_file_is_saved_once_and_an_existing_voice_only_on_overwrite(tmp_path: Path):
    seed_voice(tmp_path / "voices", "taken")
    form = {"name": "Taken", "transcript": "Hello there.", "language": "English"}
    with (
        patch("voices.workflow.clone_voice.normalize_upload_audio", side_effect=normalize) as decode,
        patch("voices.workflow.clone_voice.convert_to_reference_audio", return_value=PCM / 32767.0),
        studio_client(tmp_path) as client,
    ):
        refused = client.post(
            "/api/clone/save-file", files={"audio": ("t.wav", CLIP)}, data={"voice_id": "taken", **form}
        )
        decoded_before = decode.call_count
        replaced = client.post(
            "/api/clone/save-file",
            files={"audio": ("t.wav", CLIP)},
            data={"voice_id": "taken", "overwrite": "true", **form},
        )

    assert refused.status_code == 400 and refused.json()["error_code"] == "VoiceAlreadyExistsError"
    assert decoded_before == 0
    assert replaced.status_code == 200
    record = replaced.json()["record"]
    assert (record["id"], record["reference_text"], record["source"]["kind"]) == ("taken", "Hello there.", "clone")


def test_upload_spool_double_decode(tmp_path: Path):
    """The cold read's case: a take sent as a file is decoded once, in the bounded child, and saved from that WAV;
    no copy of it is spooled and no second, unbounded conversion runs."""
    spool, spooled = tmp_path / "spool", []
    form = {"voice_id": "taken", "name": "Taken", "transcript": "Hello there.", "language": "English"}
    publish_voice = publication.publish_voice

    def counting(*arguments: Any, **options: Any) -> Any:
        spooled.append(sorted(path.name for path in spool.rglob("*.wav")))
        return publish_voice(*arguments, **options)

    with (
        patch("voices.workflow.clone_voice.normalize_upload_audio", side_effect=normalize) as decode,
        patch("voices.workflow.clone_voice.convert_to_reference_audio", return_value=PCM / 32767.0) as convert,
        patch.object(publication, "publish_voice", side_effect=counting),
        studio_client(tmp_path, spool_parent=spool) as client,
    ):
        saved = client.post("/api/clone/save-file", files={"audio": ("t.wav", CLIP)}, data=form)

    assert saved.status_code == 200, saved.text
    assert (decode.call_count, convert.call_count) == (1, 0)
    assert len(spooled) == 1 and len(spooled[0]) <= 1, spooled
    reference = tmp_path / "voices" / "taken" / REFERENCE_AUDIO_NAME
    assert reference.read_bytes() == wav_bytes(PCM, 24_000), "Saved exactly as the bounded child decoded it."


def test_the_outputs_route_reads_one_voices_pairs_or_the_one_named(tmp_path: Path):
    seed_voice(tmp_path / "voices", "test_voice")
    with studio_client(tmp_path) as client:
        view = client.post(
            "/api/jobs/render",
            json={"client_key": "r1", "request": {"kind": "render", "voice_id": "test_voice", "text": "Hi."}},
        ).json()
        assert finished(client, view)["state"] == "done"
        listed = client.get("/api/outputs", params={"voice": "test_voice"}).json()
        wav = list_output_artifacts(tmp_path / "outputs", "test_voice")[0].wav_path.name
        named = client.get("/api/outputs", params={"voice": "test_voice", "name": wav}).json()
        missing = client.get("/api/outputs", params={"voice": "test_voice", "name": "nothing.wav"})

    assert len(listed) == 1 and listed == named
    assert listed[0]["audio_url"] == f"/api/outputs/test_voice/{wav}"
    assert (missing.status_code, missing.json()["error_code"]) == (400, "InvalidInputError")  # Not an output name.
