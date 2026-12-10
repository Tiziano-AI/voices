"""The DGX Spark's engine: the workflows' four calls, run by the lane's worker on the GPU.

:class:`WorkerEngine` answers ``model`` from the Spark catalogue without a worker. Each other call runs inside the
lane's call for its job: it writes the call's input into a fresh private ``calls/<call>/`` folder of the worker's
root (a reference goes to ``refs/ref-<sha256>.wav`` once), sends one request through the lane, reads what the worker
wrote back without following links, checks it against the reply, and removes the folder. A refusal from the worker
or engine is a :class:`~voices.domain.errors.GenerationError`; how the worker ended is the lane's to say. Each
result's runtime names the call, its checkpoint, the worker's CUDA and engine, and the facts the engine reported.
``docs/spark-worker.md`` owns the files and frames.
"""

import hashlib
import os
import stat
import uuid
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from typing import Final

import numpy as np
from pydantic import ValidationError

from voices.catalog import SPARK, Catalogue
from voices.domain.alignment_contracts import OPTIONAL_ALIGNMENT_TOKENIZERS, AlignmentWord
from voices.domain.create_contracts import TranscriptionDraft, TranscriptionSegment
from voices.domain.engine_contracts import EngineAlignment, EngineAudio, EngineTranscript, ModelPin, Role
from voices.domain.errors import GenerationError, InvalidInputError, MissingDependencyError
from voices.spark.custody.lane import CustodyLane
from voices.spark_worker import protocol
from voices.spark_worker.protocol import Frame
from voices.store import durable

INPUT: Final = "input.f32"
STT_RATE: Final = 16_000
_READ: Final = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC


class WorkerEngine:
    """Design, speak, recognize and align in the lane's worker; call it only inside ``lane.call``."""

    def __init__(self, lane: CustodyLane, catalogue: Catalogue = SPARK) -> None:
        self._lane = lane
        self._catalogue = catalogue

    def model(self, role: Role, revision: str | None = None) -> ModelPin:
        return self._catalogue.model(role, revision)

    def require_alignment(self, language: str) -> None:
        tokenizer = OPTIONAL_ALIGNMENT_TOKENIZERS.get(language)
        if tokenizer is not None:
            raise MissingDependencyError(
                f"{language} alignment needs the '{tokenizer}' tokenizer, which the DGX Spark's engine does not have."
            )

    def design(self, *, text: str, instruct: str, language: str) -> EngineAudio:
        pin = self.model("design")
        return self._speech({"op": "design", "text": text, "instruct": instruct, "language": language}, pin)

    def speak(
        self, *, text: str, language: str, reference_audio: bytes, reference_text: str, revision: str
    ) -> EngineAudio:
        pin = self.model("base", revision)
        digest = hashlib.sha256(reference_audio).hexdigest()
        self._reference(reference_audio, digest)
        frame: Frame = {"op": "clone", "text": text, "language": language, "ref": f"ref-{digest}.wav"}
        frame |= {"ref_sha256": digest, "ref_text": reference_text, "ref_text_sha256": _sha(reference_text.encode())}
        return self._speech(frame, pin)

    def recognize(self, *, audio16k: np.ndarray, language: str, revision: str) -> EngineTranscript:
        pin = self.model("asr", revision)
        with self._call(audio16k) as (call, digest, _):
            frame = {"op": "recognize", "audio": INPUT, "audio_sha256": digest, "language": language}
            reply = self._ask({**frame, "call": call})
        transcript = reply["transcript"].strip()
        if not transcript:
            raise GenerationError("Speech recognition on the DGX Spark returned no transcript.")
        seconds = len(audio16k) / STT_RATE
        try:
            segment = TranscriptionSegment(text=transcript, language=language, start=0.0, end=seconds)
            draft = TranscriptionDraft(
                transcript=transcript, language=language, duration_seconds=seconds, segments=[segment]
            )
        except ValidationError as error:
            raise GenerationError(f"Speech recognition returned an unusable transcript: {error}") from error
        return EngineTranscript(draft, self._lane.identity.result(call, pin, reply["facts"]))

    def align(self, *, audio16k: np.ndarray, text: str, language: str, revision: str) -> EngineAlignment:
        self.require_alignment(language)
        pin = self.model("align", revision)
        with self._call(audio16k) as (call, digest, _):
            frame = {"op": "align", "audio": INPUT, "audio_sha256": digest, "text": text, "language": language}
            reply = self._ask({**frame, "call": call})
        try:
            words = tuple(AlignmentWord.model_validate(word) for word in reply["words"])
        except ValidationError as error:
            raise GenerationError(f"Word alignment returned unusable word times: {error}") from error
        return EngineAlignment(words, self._lane.identity.result(call, pin, reply["facts"]))

    def _speech(self, frame: Frame, pin: ModelPin) -> EngineAudio:
        with self._call(None) as (call, _, folder):
            reply = self._ask({**frame, "call": call})
            samples = _audio(folder, reply)
        return EngineAudio(samples, reply["sample_rate"], self._lane.identity.result(call, pin, reply["facts"]))

    def _ask(self, frame: Frame) -> Frame:
        try:
            reply = self._lane.request(frame)
        except protocol.FrameError as error:
            raise InvalidInputError(f"The DGX Spark's speech engine cannot take this request: {error}.") from error
        if reply.get("ok") is not True:
            raise GenerationError(f"The speech engine on the DGX Spark refused the call: {reply['message']}")
        return reply

    @contextmanager
    def _call(self, audio16k: np.ndarray | None) -> Iterator[tuple[str, str, int]]:
        """A new private call folder holding the input, if any: its name, the input's SHA-256 and its descriptor."""
        call = uuid.uuid4().hex
        calls = durable.open_directory(self._lane.setup.root / protocol.CALLS)
        try:
            durable.make_directory(calls, call, 0o700)
            folder = durable.open_directory(call, dir_fd=calls)
            try:
                digest = ""
                if audio16k is not None:
                    data = np.ascontiguousarray(audio16k, dtype="<f4").tobytes()
                    durable.write_file(folder, INPUT, data, 0o600)
                    digest = _sha(data)
                yield call, digest, folder
            finally:
                os.close(folder)
                with suppress(OSError):  # A worker still ending may hold it; the next worker's start clears it.
                    durable.remove_tree(calls, call)
        finally:
            os.close(calls)

    def _reference(self, data: bytes, digest: str) -> None:
        """Put a reference in ``refs/`` under its content address, whole or not at all."""
        name = f"ref-{digest}.wav"
        refs = durable.open_directory(self._lane.setup.root / protocol.REFS)
        try:
            if durable.is_regular_file(durable.entry(refs, name)):
                return
            partial = f".{name}.part"
            with suppress(FileNotFoundError):
                durable.unlink(refs, partial)
            durable.write_file(refs, partial, data, 0o600)
            durable.rename(refs, partial, name)
        finally:
            os.close(refs)


def _audio(folder: int, reply: Frame) -> np.ndarray:
    """The samples the worker wrote to ``out.wav``, refused unless they are exactly what its reply describes."""
    try:
        fd = os.open(protocol.OUT_WAV, _READ, dir_fd=folder)
    except OSError as error:
        raise GenerationError(f"The speech engine's audio cannot be read: {error.strerror or error}.") from error
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise GenerationError("The speech engine's audio is not a plain file.")
        data = handle.read(protocol.WAV_HEADER_BYTES + protocol.MAX_AUDIO_BYTES + 1)
    try:
        if _sha(data) != reply["sha256"]:
            raise protocol.FrameError("it differs from the SHA-256 in the reply")
        rate, raw = protocol.split_float_wav(data)
        if rate != reply["sample_rate"] or len(raw) // 4 != reply["samples"]:
            raise protocol.FrameError("its rate or length differs from the reply")
    except protocol.FrameError as error:
        raise GenerationError(f"The speech engine's audio is unusable: {error}.") from error
    samples = np.frombuffer(raw, dtype="<f4").astype(np.float32)
    if not np.isfinite(samples).all():
        raise GenerationError("The speech engine's audio holds samples that are not numbers.")
    return samples


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()
