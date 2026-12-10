import os
import shutil
import signal
import subprocess
import sys
import time
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from voices.adapter import ffmpeg_audio
from voices.adapter.ffmpeg_audio import (
    convert_to_reference_audio,
    normalize_upload_audio,
    normalized_upload_max_bytes,
    record_guided_audio,
)
from voices.domain.errors import AudioConversionError, InvalidInputError, MissingDependencyError, RecordingError
from voices.store.library_store import write_wav

FAKE_FFMPEG = """
import os, sys, time, wave
argv = sys.argv[1:]
open(os.environ["FAKE_FFMPEG_ARGV"], "w").write("\\n".join(argv))
mode = os.environ["FAKE_FFMPEG_MODE"]
if mode == "hang":
    time.sleep(60)
if mode == "noisy":
    sys.stderr.write("noise " * 200_000 + "\\nfinal decoder complaint\\n")
    sys.exit(1)
if mode == "unapproved":
    sys.stderr.write("[in#0] Format not on whitelist 'wav'\\n[in#0] Error opening input: Invalid argument\\n")
    sys.exit(1)
with wave.open(argv[-1].removeprefix("file:"), "wb") as out:
    out.setnchannels(1)
    out.setsampwidth(2)
    out.setframerate(24000)
    out.writeframes(bytes(2 * int(float(mode) * 24000)))
"""


def test_write_wav_creates_valid_file(tmp_path):
    path = tmp_path / "test.wav"
    audio = np.zeros(2400, dtype=np.float32)
    write_wav(path, audio, 24000)

    with wave.open(str(path), "rb") as wav_file:
        assert wav_file.getnchannels() == 1
        assert wav_file.getsampwidth() == 2
        assert wav_file.getframerate() == 24000
        assert wav_file.getnframes() == 2400


def test_write_wav_clamps_values(tmp_path):
    path = tmp_path / "test.wav"
    audio = np.array([-2.0, -1.0, 0.0, 1.0, 2.0], dtype=np.float32)
    write_wav(path, audio, 24000)

    with wave.open(str(path), "rb") as wav_file:
        frames = wav_file.readframes(5)
    pcm = np.frombuffer(frames, dtype=np.int16)
    assert pcm[0] == -32767
    assert pcm[4] == 32767
    assert pcm[2] == 0


def test_write_wav_silence(tmp_path):
    path = tmp_path / "silence.wav"
    audio = np.zeros(100, dtype=np.float32)
    write_wav(path, audio, 16000)

    with wave.open(str(path), "rb") as wav_file:
        assert wav_file.getframerate() == 16000
        frames = wav_file.readframes(100)
    pcm = np.frombuffer(frames, dtype=np.int16)
    assert np.all(pcm == 0)


@patch("voices.adapter.ffmpeg_audio.shutil")
def test_convert_missing_ffmpeg_raises(mock_shutil, tmp_path):
    mock_shutil.which.return_value = None
    with pytest.raises(MissingDependencyError, match="ffmpeg is required"):
        convert_to_reference_audio(tmp_path / "input.wav")


@patch("voices.adapter.ffmpeg_audio.shutil")
@patch("voices.adapter.ffmpeg_audio.subprocess")
def test_convert_returns_float32_mono(mock_subprocess, mock_shutil, tmp_path):
    mock_shutil.which.return_value = "/usr/local/bin/ffmpeg"
    pcm_bytes = np.zeros(100, dtype=np.int16).tobytes()
    mock_subprocess.run.return_value = MagicMock(stdout=pcm_bytes, returncode=0)
    mock_subprocess.CalledProcessError = subprocess.CalledProcessError

    result = convert_to_reference_audio(tmp_path / "input.opus", sample_rate=24000)

    assert result.dtype == np.float32
    assert result.shape == (100,)
    assert np.all(result == 0.0)
    call_args = mock_subprocess.run.call_args[0][0]
    assert call_args[0] == "ffmpeg"
    assert "-ar" in call_args
    assert call_args[call_args.index("-ar") + 1] == "24000"
    assert "-ac" in call_args
    assert call_args[call_args.index("-ac") + 1] == "1"


@patch("voices.adapter.ffmpeg_audio.shutil")
@patch("voices.adapter.ffmpeg_audio.subprocess")
def test_convert_rejects_empty_decoded_audio(mock_subprocess, mock_shutil, tmp_path):
    mock_shutil.which.return_value = "/usr/local/bin/ffmpeg"
    mock_subprocess.run.return_value = MagicMock(stdout=b"", returncode=0)
    mock_subprocess.CalledProcessError = subprocess.CalledProcessError

    with pytest.raises(AudioConversionError, match="no decodable audio"):
        convert_to_reference_audio(tmp_path / "empty.wav")


@patch("voices.adapter.ffmpeg_audio.shutil")
@patch("voices.adapter.ffmpeg_audio.subprocess")
def test_convert_normalizes_int16_range(mock_subprocess, mock_shutil, tmp_path):
    mock_shutil.which.return_value = "/usr/local/bin/ffmpeg"
    pcm = np.array([32767, -32767, 0, 16384], dtype=np.int16)
    mock_subprocess.run.return_value = MagicMock(stdout=pcm.tobytes(), returncode=0)
    mock_subprocess.CalledProcessError = subprocess.CalledProcessError

    result = convert_to_reference_audio(tmp_path / "loud.wav")

    assert abs(result[0] - 1.0) < 1e-4
    assert abs(result[1] + 1.0) < 1e-4
    assert result[2] == 0.0
    assert 0.49 < result[3] < 0.51


@patch("voices.adapter.ffmpeg_audio.shutil")
@patch("voices.adapter.ffmpeg_audio.subprocess")
def test_convert_ffmpeg_failure_raises(mock_subprocess, mock_shutil, tmp_path):
    mock_shutil.which.return_value = "/usr/local/bin/ffmpeg"
    mock_subprocess.CalledProcessError = subprocess.CalledProcessError
    mock_subprocess.run.side_effect = subprocess.CalledProcessError(
        1,
        "ffmpeg",
        stderr=b"No such file or directory\nCorrupt header detected",
    )

    with pytest.raises(AudioConversionError, match="Corrupt header detected"):
        convert_to_reference_audio(tmp_path / "broken.aac")


@patch("voices.adapter.ffmpeg_audio.shutil")
@patch("voices.adapter.ffmpeg_audio.subprocess")
def test_convert_custom_sample_rate(mock_subprocess, mock_shutil, tmp_path):
    mock_shutil.which.return_value = "/usr/local/bin/ffmpeg"
    pcm_bytes = np.zeros(10, dtype=np.int16).tobytes()
    mock_subprocess.run.return_value = MagicMock(stdout=pcm_bytes, returncode=0)
    mock_subprocess.CalledProcessError = subprocess.CalledProcessError

    convert_to_reference_audio(tmp_path / "input.mp3", sample_rate=16000)

    call_args = mock_subprocess.run.call_args[0][0]
    assert call_args[call_args.index("-ar") + 1] == "16000"


@patch("voices.adapter.ffmpeg_audio.shutil")
@patch("voices.adapter.ffmpeg_audio.subprocess")
def test_record_guided_audio_calls_ffmpeg(mock_subprocess, mock_shutil, tmp_path):
    mock_shutil.which.return_value = "/usr/local/bin/ffmpeg"
    mock_subprocess.run.return_value = MagicMock(returncode=0)
    mock_subprocess.CalledProcessError = subprocess.CalledProcessError

    record_guided_audio(tmp_path / "take.wav", duration_seconds=14.0)

    call_args = mock_subprocess.run.call_args[0][0]
    assert call_args[0] == "ffmpeg"
    assert "-t" in call_args
    assert call_args[call_args.index("-t") + 1] == "14.0"
    assert call_args[-1].endswith("take.wav")


@patch("voices.adapter.ffmpeg_audio.shutil")
@patch("voices.adapter.ffmpeg_audio.subprocess")
def test_record_guided_audio_raises_on_failure(mock_subprocess, mock_shutil, tmp_path):
    mock_shutil.which.return_value = "/usr/local/bin/ffmpeg"
    mock_subprocess.CalledProcessError = subprocess.CalledProcessError
    mock_subprocess.run.side_effect = subprocess.CalledProcessError(
        1,
        "ffmpeg",
        stderr=b"Permission denied",
    )

    with pytest.raises(RecordingError, match="Permission denied"):
        record_guided_audio(tmp_path / "take.wav", duration_seconds=14.0)


@pytest.fixture
def fake_ffmpeg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Put a scripted ffmpeg first on PATH; it records its arguments and acts out FAKE_FFMPEG_MODE."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    executable = bin_dir / "ffmpeg"
    executable.write_text(f"#!{sys.executable}\n{FAKE_FFMPEG}", encoding="utf-8")
    executable.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_FFMPEG_ARGV", str(tmp_path / "argv.txt"))
    return tmp_path / "argv.txt"


def _normalize(tmp_path: Path, mode: str, monkeypatch: pytest.MonkeyPatch, **limits: float) -> float:
    monkeypatch.setenv("FAKE_FFMPEG_MODE", mode)
    source = tmp_path / "upload"
    source.write_bytes(b"uploaded bytes")
    bounds = {"max_seconds": 3.0, "timeout_seconds": 10.0, **limits}
    return normalize_upload_audio(source, tmp_path / "normalized.wav", sample_rate=24000, **bounds)


def test_upload_decoding_opens_only_the_local_file_with_approved_formats(fake_ffmpeg, tmp_path, monkeypatch):
    assert _normalize(tmp_path, "2.5", monkeypatch) == 2.5
    argv = fake_ffmpeg.read_text().split("\n")

    def option(name: str) -> str:
        return argv[argv.index(name) + 1]

    assert option("-protocol_whitelist") == "file"
    assert option("-format_whitelist") == "wav,aiff,caf,mp3,flac,ogg,webm,mp4,aac"
    assert {"opus", "aac", "mp3float", "pcm_s16le", "vorbis"} <= set(option("-codec_whitelist").split(","))
    assert option("-i") == f"file:{tmp_path / 'upload'}"
    assert (option("-map"), option("-t"), option("-ac"), option("-ar")) == ("0:a:0", "4.000", "1", "24000")
    assert "-nostdin" in argv and "-n" in argv


def test_upload_longer_than_the_cap_is_refused(fake_ffmpeg, tmp_path, monkeypatch):
    with pytest.raises(InvalidInputError, match="longer than the 3s upload limit"):
        _normalize(tmp_path, "3.5", monkeypatch)


def test_upload_without_samples_is_refused(fake_ffmpeg, tmp_path, monkeypatch):
    with pytest.raises(InvalidInputError, match="no decodable audio"):
        _normalize(tmp_path, "0", monkeypatch)


def test_upload_decoding_is_killed_at_its_time_limit(fake_ffmpeg, tmp_path, monkeypatch):
    started = time.monotonic()
    with pytest.raises(AudioConversionError, match="longer than 0.5s and was stopped"):
        _normalize(tmp_path, "hang", monkeypatch, timeout_seconds=0.5)
    assert time.monotonic() - started < 10


def test_upload_decoding_keeps_only_bounded_diagnostics(fake_ffmpeg, tmp_path, monkeypatch):
    with pytest.raises(AudioConversionError) as caught:
        _normalize(tmp_path, "noisy", monkeypatch)
    assert str(caught.value) == "ffmpeg could not decode the upload: final decoder complaint"


def test_unapproved_upload_format_is_named(fake_ffmpeg, tmp_path, monkeypatch):
    with pytest.raises(InvalidInputError, match="Unsupported or unreadable audio"):
        _normalize(tmp_path, "unapproved", monkeypatch)


def test_upload_decoding_requires_ffmpeg(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(MissingDependencyError):
        _normalize(tmp_path, "1", monkeypatch)


real_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs the local ffmpeg executable")


def _silent_stereo_wav(path: Path, seconds: float) -> Path:
    with wave.open(str(path), "wb") as wav_file:
        wav_file.setnchannels(2)
        wav_file.setsampwidth(2)
        wav_file.setframerate(48000)
        wav_file.writeframes(bytes(4 * int(seconds * 48000)))
    return path


@real_ffmpeg
def test_real_ffmpeg_normalizes_an_approved_upload_within_its_cap(tmp_path):
    source = _silent_stereo_wav(tmp_path / "upload", 3.0)
    destination = tmp_path / "normalized.wav"

    seconds = normalize_upload_audio(source, destination, sample_rate=24000, max_seconds=10, timeout_seconds=30)

    assert seconds == 3.0
    with wave.open(str(destination), "rb") as normalized:
        assert (normalized.getnchannels(), normalized.getsampwidth(), normalized.getframerate()) == (1, 2, 24000)
    longer = _silent_stereo_wav(tmp_path / "longer", 5.0)
    with pytest.raises(InvalidInputError, match="longer than the 2s upload limit"):
        normalize_upload_audio(longer, tmp_path / "over.wav", sample_rate=24000, max_seconds=2, timeout_seconds=30)
    # The overrun is decoded only to its extra second, inside the bound the studio reserves for it.
    assert 3 * 24000 * 2 <= (tmp_path / "over.wav").stat().st_size <= normalized_upload_max_bytes(24000, 2)


@real_ffmpeg
@pytest.mark.parametrize(
    "listing",
    [
        "ffconcat version 1.0\nfile 'secret.wav'\n",
        "#EXTM3U\n#EXT-X-TARGETDURATION:3\n#EXTINF:3,\nsecret.wav\n#EXT-X-ENDLIST\n",
    ],
)
def test_real_ffmpeg_refuses_playlists_that_would_read_other_files(tmp_path, listing):
    _silent_stereo_wav(tmp_path / "secret.wav", 1.0)
    source = tmp_path / "upload"
    source.write_text(listing, encoding="utf-8")

    with pytest.raises(InvalidInputError, match="Unsupported or unreadable audio"):
        normalize_upload_audio(source, tmp_path / "out.wav", sample_rate=24000, max_seconds=10, timeout_seconds=30)
    assert not (tmp_path / "out.wav").exists()


def test_upload_decoder_is_ended_and_reaped_when_its_reader_cannot_start(fake_ffmpeg, tmp_path, monkeypatch):
    """Before, the diagnostics reader started outside the cleanup guard: a failed start left the decoder running."""
    spawned: list[subprocess.Popen[bytes]] = []
    real_popen = subprocess.Popen

    def popen(*args, **kwargs) -> subprocess.Popen[bytes]:
        spawned.append(real_popen(*args, **kwargs))
        return spawned[-1]

    class NoThread:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        def start(self) -> None:
            raise RuntimeError("can't start new thread")

    monkeypatch.setattr(ffmpeg_audio.subprocess, "Popen", popen)
    monkeypatch.setattr(ffmpeg_audio, "threading", SimpleNamespace(Thread=NoThread))
    try:
        with pytest.raises(RuntimeError, match="can't start new thread"):
            _normalize(tmp_path, "hang", monkeypatch)
        [process] = spawned
        assert process.returncode == -signal.SIGKILL  # Killed and reaped before the error left.
        assert process.stderr is not None and process.stderr.closed
    finally:
        for process in spawned:
            if process.poll() is None:
                process.kill()
                process.wait()
