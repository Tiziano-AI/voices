"""Audio capture and conversion helpers backed by the local ffmpeg executable."""

import math
import re
import shutil
import subprocess
import threading
import wave
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import IO

import numpy as np

from voices.config import FALLBACK_SAMPLE_RATE
from voices.domain.errors import AudioConversionError, InvalidInputError, MissingDependencyError, RecordingError

DEFAULT_MICROPHONE_INPUT = "none:default"
# Containers and decoders an untrusted upload may use: browser recorders (WebM/Ogg Opus, MP4 AAC) and common files.
APPROVED_UPLOAD_DEMUXERS = ("wav", "aiff", "caf", "mp3", "flac", "ogg", "webm", "mp4", "aac")
APPROVED_UPLOAD_DECODERS = (
    *(f"pcm_{kind}{order}" for kind in ("s16", "s24", "s32", "f32", "f64") for order in ("le", "be")),
    *("pcm_u8", "mp3float", "mp3", "aac", "alac", "flac", "vorbis", "opus"),
)
APPROVED_UPLOAD_LABEL = "WAV, AIFF, CAF, MP3, FLAC, Ogg, WebM or MP4/M4A audio"
UPLOAD_DIAGNOSTIC_BYTES = 2048
UPLOAD_OVERRUN_SECONDS = 1.0  # decoded past the cap, so an overrun is proven rather than cut silently
UPLOAD_OUTPUT_SLACK_BYTES = 1024 * 1024  # the WAV header, generously
_CONTROL_CHARACTERS = re.compile(r"[\x00-\x1f\x7f]")


def _require_ffmpeg() -> None:
    if shutil.which("ffmpeg") is None:
        raise MissingDependencyError("ffmpeg is required for audio conversion. Install it and retry.")


def _extract_ffmpeg_error(stderr: bytes | str | None, *, label: str) -> str:
    if isinstance(stderr, bytes):
        detail = stderr.decode(errors="replace").strip()
    elif isinstance(stderr, str):
        detail = stderr.strip()
    else:
        detail = ""
    final_line = detail.splitlines()[-1] if detail else "unknown ffmpeg failure"
    return f"ffmpeg failed on {label}: {final_line}"


def convert_to_reference_audio(
    source: Path,
    sample_rate: int = FALLBACK_SAMPLE_RATE,
) -> np.ndarray:
    """Convert an audio file into mono float32 PCM at the requested sample rate."""
    _require_ffmpeg()
    try:
        result = subprocess.run(
            [
                "ffmpeg",
                "-i",
                str(source),
                "-f",
                "s16le",
                "-acodec",
                "pcm_s16le",
                "-ar",
                str(sample_rate),
                "-ac",
                "1",
                "pipe:1",
            ],
            capture_output=True,
            check=True,
        )
    except subprocess.CalledProcessError as exc:
        raise AudioConversionError(_extract_ffmpeg_error(exc.stderr, label=source.name)) from exc
    pcm = np.frombuffer(result.stdout, dtype=np.int16)
    if pcm.size == 0:
        raise AudioConversionError(f"ffmpeg returned no decodable audio for {source.name}.")
    return pcm.astype(np.float32) / 32767.0


def normalized_upload_max_bytes(sample_rate: int, max_seconds: float) -> int:
    """Largest WAV :func:`normalize_upload_audio` writes: mono PCM16 up to the cap plus the overrun second."""
    return math.ceil((max_seconds + UPLOAD_OVERRUN_SECONDS) * sample_rate) * 2 + UPLOAD_OUTPUT_SLACK_BYTES


def normalize_upload_audio(
    source: Path,
    destination: Path,
    *,
    sample_rate: int,
    max_seconds: float,
    timeout_seconds: float,
) -> float:
    """Decode one untrusted upload into a new mono PCM16 WAV in a bounded CPU child; return its seconds.

    Only the local file, approved containers and approved decoders open. At most ``max_seconds`` plus one
    second (to prove an overrun) are decoded, so the output never passes :func:`normalized_upload_max_bytes`;
    the child is killed at ``timeout_seconds``, and only the tail of its diagnostics is kept. The result is
    refused unless it is non-empty, normalized and within the cap.
    """
    _require_ffmpeg()
    command = [
        "ffmpeg",
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-protocol_whitelist",
        "file",
        "-format_whitelist",
        ",".join(APPROVED_UPLOAD_DEMUXERS),
        "-codec_whitelist",
        ",".join(APPROVED_UPLOAD_DECODERS),
        "-i",
        f"file:{source}",
        "-map",
        "0:a:0",
        "-t",
        f"{max_seconds + UPLOAD_OVERRUN_SECONDS:.3f}",
        "-ac",
        "1",
        "-ar",
        str(sample_rate),
        "-c:a",
        "pcm_s16le",
        "-f",
        "wav",
        "-n",
        f"file:{destination}",
    ]
    failure = _run_bounded(command, timeout_seconds)
    if failure is not None:
        raise _upload_decode_error(failure.replace(f"file:{source}", "upload").replace(f"file:{destination}", "output"))
    seconds = _normalized_seconds(destination, sample_rate)
    if seconds > max_seconds:
        raise InvalidInputError(f"Audio is longer than the {max_seconds:g}s upload limit. Trim it and try again.")
    return seconds


def _run_bounded(command: list[str], timeout_seconds: float) -> str | None:
    """Run one child to exit or deadline, keeping only its diagnostic tail; return that tail on failure.

    From the moment the child exists, every way out of here (its diagnostics reader failing to start included) ends
    it and reaps it before returning or raising, so an upload's reservation never outlives its decoder.
    """
    process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    tail = bytearray()
    reader: threading.Thread | None = None
    returncode: int | None = None
    try:
        started = threading.Thread(target=_keep_tail, args=(process.stderr, tail), daemon=True)
        started.start()
        reader = started
        returncode = process.wait(timeout=timeout_seconds)
    except subprocess.TimeoutExpired:
        pass
    finally:
        _end(process, reader)
    if returncode is None:
        raise AudioConversionError(f"Decoding the upload took longer than {timeout_seconds:g}s and was stopped.")
    return None if returncode == 0 else tail.decode(errors="replace")


def _end(process: subprocess.Popen[bytes], reader: threading.Thread | None) -> None:
    """Kill the child unless it has exited and reap it, then let its diagnostics reader finish and close the pipe."""
    try:
        if process.poll() is None:
            process.kill()
        process.wait()
    finally:
        if reader is not None:
            reader.join()
        if process.stderr is not None:
            process.stderr.close()


def _keep_tail(stream: IO[bytes], tail: bytearray) -> None:
    """Drain one pipe so the child never blocks, retaining only its last bytes."""
    while chunk := stream.read(4096):
        tail.extend(chunk)
        del tail[:-UPLOAD_DIAGNOSTIC_BYTES]


def _upload_decode_error(diagnostics: str) -> AudioConversionError | InvalidInputError:
    """Name an unsupported, unreadable or audio-less upload plainly; otherwise report ffmpeg's last line, bounded."""
    if "not on whitelist" in diagnostics or "Invalid data found when processing input" in diagnostics:
        return InvalidInputError(f"Unsupported or unreadable audio. Upload {APPROVED_UPLOAD_LABEL}.")
    if "matches no streams" in diagnostics:
        return InvalidInputError("The upload contains no audio stream.")
    lines = [line.strip() for line in diagnostics.splitlines() if line.strip()]
    detail = _CONTROL_CHARACTERS.sub(" ", lines[-1])[:300] if lines else "unknown ffmpeg failure"
    return AudioConversionError(f"ffmpeg could not decode the upload: {detail}")


def _normalized_seconds(path: Path, sample_rate: int) -> float:
    """Return the duration of ffmpeg's normalized output after checking its exact shape."""
    try:
        with wave.open(str(path), "rb") as normalized:
            shape = (normalized.getnchannels(), normalized.getsampwidth(), normalized.getframerate())
            frames = normalized.getnframes()
    except (OSError, EOFError, wave.Error) as exc:
        raise AudioConversionError(f"ffmpeg did not produce a readable normalized WAV: {exc}") from exc
    if shape != (1, 2, sample_rate):
        raise AudioConversionError(f"ffmpeg produced {shape} instead of mono 16-bit {sample_rate} Hz audio.")
    if frames == 0:
        raise InvalidInputError("The upload contains no decodable audio.")
    return frames / sample_rate


def record_guided_audio(
    destination: Path,
    duration_seconds: float,
    sample_rate: int = FALLBACK_SAMPLE_RATE,
) -> None:
    """Capture one timed microphone clip into a WAV file."""
    _require_ffmpeg()
    try:
        subprocess.run(
            [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "avfoundation",
                "-i",
                DEFAULT_MICROPHONE_INPUT,
                "-t",
                f"{duration_seconds:.1f}",
                "-ac",
                "1",
                "-ar",
                str(sample_rate),
                "-c:a",
                "pcm_s16le",
                "-y",
                str(destination),
            ],
            capture_output=True,
            check=True,
        )
    except subprocess.CalledProcessError as exc:
        raise RecordingError(_extract_ffmpeg_error(exc.stderr, label="default microphone")) from exc


@contextmanager
def free_recording(
    destination: Path,
    sample_rate: int = FALLBACK_SAMPLE_RATE,
) -> Iterator[None]:
    """Own one microphone process until it has stopped and been collected."""
    _require_ffmpeg()
    try:
        process = subprocess.Popen(
            [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "avfoundation",
                "-i",
                DEFAULT_MICROPHONE_INPUT,
                "-ac",
                "1",
                "-ar",
                str(sample_rate),
                "-c:a",
                "pcm_s16le",
                "-y",
                str(destination),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
    except OSError as exc:
        raise RecordingError(f"Unable to start microphone capture: {exc}") from exc
    primary_error: BaseException | None = None
    try:
        yield
    except BaseException as error:
        primary_error = error
        raise
    finally:
        try:
            _finish_free_recording(process)
        except BaseException as cleanup_error:
            if primary_error is None:
                raise
            detail = str(cleanup_error) or type(cleanup_error).__name__
            primary_error.add_note(f"Microphone capture cleanup failed: {detail}")
            for note in getattr(cleanup_error, "__notes__", ()):
                primary_error.add_note(note)


def _kill_and_reap(process: subprocess.Popen[str]) -> None:
    """Collect a failed capture even if an interrupt arrives during retirement."""
    try:
        while True:
            try:
                process.kill()
                break
            except KeyboardInterrupt:
                continue
        try:
            process.communicate()
        except KeyboardInterrupt:
            pass
    finally:
        try:
            while True:
                try:
                    process.wait()
                    break
                except KeyboardInterrupt:
                    continue
        finally:
            for stream in (process.stdin, process.stderr):
                if stream is not None:
                    stream.close()


def _finish_free_recording(process: subprocess.Popen[str]) -> None:
    """Request a cooperative stop, otherwise force retirement and reject the take."""
    try:
        _stdout, stderr = process.communicate(input="q\n", timeout=15)
    except BaseException as error:
        failure: BaseException = error
        if isinstance(error, Exception):
            failure = RecordingError(f"Microphone capture did not stop cleanly: {error}")
        try:
            _kill_and_reap(process)
        except BaseException as cleanup_error:
            failure.add_note(f"Forced microphone cleanup failed: {cleanup_error!r}")
        if failure is error:
            raise
        raise failure from error
    if process.returncode != 0:
        raise RecordingError(_extract_ffmpeg_error(stderr, label="default microphone"))
