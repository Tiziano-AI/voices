"""What the DGX Spark's commands ask its service: the library, the outputs and the GPU are the service's, so a
command there reads, saves and generates through it, and returns what the Mac's command computes itself.

Audio and text a command reads from the person's files go to the service as request bodies, never as paths it
would open; engine work goes as jobs (``voices.spark.follow``). A ``--library`` or ``--out-dir`` other than the
service's is refused, since nothing else on the machine may write there. A save or a delete is not a job: when its
answer is lost, the command says it may have happened rather than sending it again. ``docs/spark-cli.md`` owns
this contract.
"""

from dataclasses import dataclass
from pathlib import Path
from typing import Final
from urllib.parse import quote, unquote

from pydantic import BaseModel, TypeAdapter, ValidationError

from voices.config import get_library_path
from voices.domain.alignment_contracts import AlignmentResult
from voices.domain.contracts import VoiceRecord, require_voice_id
from voices.domain.errors import InvalidInputError, ServiceControlError, VoicesError
from voices.domain.transcription_contracts import TranscriptionResult
from voices.edge.contracts import CloneReviewDraft, RenderArtifact, ServiceView, VoiceDetail, VoiceSummary
from voices.edge.job_views import JobView
from voices.jobs.stages import DesignJob, DesignRow, RenderJob
from voices.spark.client import LostConnection, ServiceClient
from voices.spark.follow import Body, Follower, Say, finished_stage, new_client_key, stage_failure
from voices.store.output_store import OutputArtifact

SUMMARIES: Final = TypeAdapter(list[VoiceSummary])
ARTIFACTS: Final = TypeAdapter(list[RenderArtifact])


@dataclass(frozen=True, slots=True)
class Remote:
    """One command's connection to the service: the service as it answered, and the jobs it follows there."""

    client: ServiceClient
    service: ServiceView
    jobs: Follower

    @property
    def library(self) -> Path:
        return Path(self.service.library)

    @property
    def outputs(self) -> Path:
        return Path(self.service.outputs)

    def voices(self) -> list[VoiceSummary]:
        """Every saved voice, oldest first, as ``voices list`` reads them."""
        return _parsed(SUMMARIES, self.client.request("GET", "/api/voices").content)

    def voice(self, voice_id: str) -> VoiceRecord:
        """One saved voice's record."""
        path = f"/api/voices/{quote(require_voice_id(voice_id), safe='')}"
        return _parsed(VoiceDetail, self.client.request("GET", path).content).record

    def delete(self, record: VoiceRecord) -> None:
        """Delete the saved voice ``record`` was read from, never one saved again under its id since; a lost answer
        leaves it unknown whether it went."""
        voice_id = require_voice_id(record.id)
        params = {"generation": record.generation, "client_key": new_client_key()}
        try:
            self.client.request("DELETE", f"/api/voices/{quote(voice_id, safe='')}", params=params)
        except LostConnection as error:
            raise LostConnection(f"{error} It may have deleted '{voice_id}': `voices show {voice_id}` says.") from None

    def outputs_of(self, voice_id: str, name: str | None = None) -> list[OutputArtifact]:
        """One voice's outputs pairs, newest first; with ``name`` (a WAV or sidecar file name) only that pair."""
        params = {"voice": voice_id} if name is None else {"voice": voice_id, "name": name}
        found = _parsed(ARTIFACTS, self.client.request("GET", "/api/outputs", params=params).content)
        return [self._artifact(artifact) for artifact in found]

    def design(self, rows: list[DesignRow], *, overwrite: bool) -> list[VoiceRecord | VoicesError]:
        """Design and save one voice per row, in one job; each row's record as the job saved it, whatever holds its
        id since, or why it failed, in order."""
        view = self._json_job("design", DesignJob(rows=tuple(rows), overwrite=overwrite))
        outcomes: list[VoiceRecord | VoicesError] = []
        for stage in view.stages:
            if stage.state == "failed":
                outcomes.append(stage_failure(stage))
                continue
            saved = finished_stage(view, stage.index).voice
            if saved is None:
                raise ServiceControlError(f"Job {view.id} designed a voice but does not say which.")
            outcomes.append(saved)
        return outcomes

    def render(self, request: RenderJob) -> OutputArtifact:
        """Speak one line and save it to the outputs; the pair as saved."""
        view = self._json_job("render", request)
        artifact = finished_stage(view).artifact
        if artifact is None:
            raise ServiceControlError(f"Job {view.id} rendered speech, but its outputs pair is no longer there.")
        return self._artifact(artifact)

    def review(self, audio: Path, sound: bytes, form: dict[str, str]) -> tuple[CloneReviewDraft, bytes]:
        """Review one clip as a take to clone: its transcript draft and the 24 kHz take the draft is of."""
        view = self._upload_job("/api/jobs/review", audio.name, sound, {"review_policy": "import", **form})
        review = finished_stage(view).review
        if review is None:
            raise ServiceControlError(f"Job {view.id} reviewed the take but shows no draft.")
        return review, self.client.request("GET", f"/api/jobs/{view.id}/stages/0/audio").content

    def save_clone(self, take: Path, sound: bytes, form: dict[str, str]) -> VoiceRecord:
        """Save a reviewed take, sent as a file, as a clone voice; a lost answer leaves it unknown whether it was."""
        files = {"audio": (take.name, sound, "application/octet-stream")}
        try:
            response = self.client.request("POST", "/api/clone/save-file", data=form, files=files, timeout=180.0)
        except LostConnection as error:
            voice_id = form["voice_id"]
            raise LostConnection(f"{error} It may have saved '{voice_id}': `voices show {voice_id}` says.") from None
        return _parsed(VoiceDetail, response.content).record

    def transcribe(self, source: Path, sound: bytes, *, language: str, model_revision: str) -> TranscriptionResult:
        """Recognize the words in one WAV; the result names it by its path here."""
        form = {"language": language, "model_revision": model_revision}
        result = finished_stage(self._upload_job("/api/jobs/transcribe", source.name, sound, form)).transcription
        if result is None:
            raise ServiceControlError("The transcription job ended without its result.")
        return result.model_copy(update={"audio": result.audio.model_copy(update={"path": str(source)})})

    def align(
        self, source: Path, sound: bytes, *, text: str, language: str, model_revision: str | None
    ) -> AlignmentResult:
        """Estimate when each supplied word is said in one clip; the result names it by its path here."""
        form = {"language": language, "text": text}
        if model_revision is not None:
            form["model_revision"] = model_revision
        result = finished_stage(self._upload_job("/api/jobs/align", source.name, sound, form)).alignment
        if result is None:
            raise ServiceControlError("The alignment job ended without its result.")
        return result.model_copy(update={"audio": result.audio.model_copy(update={"path": str(source)})})

    def _json_job(self, kind: str, request: BaseModel) -> JobView:
        document = request.model_dump(mode="json")
        return self.jobs.run(f"/api/jobs/{kind}", lambda key: {"json": {"client_key": key, "request": document}})

    def _upload_job(self, path: str, name: str, sound: bytes, form: dict[str, str]) -> JobView:
        def body(key: str) -> Body:
            return {"data": {"client_key": key, **form}, "files": {"audio": (name, sound, "application/octet-stream")}}

        return self.jobs.run(path, body)

    def _artifact(self, artifact: RenderArtifact) -> OutputArtifact:
        folder = self.outputs / artifact.record.voice_id
        wav, sidecar = (unquote(url.rsplit("/", 1)[-1]) for url in (artifact.audio_url, artifact.sidecar_url))
        return OutputArtifact(record=artifact.record, wav_path=folder / wav, sidecar_path=folder / sidecar)


def connect(
    *, say: Say | None, library: Path | None = None, uses_library: bool = True, out_dir: Path | None = None
) -> Remote:
    """Reach this DGX Spark's service, refusing another version and a library or outputs folder not its own.

    ``library`` is the command's ``--library`` (``VOICES_LIBRARY`` or ``~/.voices`` when None), checked only for a
    command that ``uses_library``; ``out_dir`` its ``--out-dir``, checked only when given.
    """
    client = ServiceClient()
    service = client.connect()
    mine, theirs = get_library_path(library), Path(service.library)
    if uses_library and mine != theirs:
        raise InvalidInputError(
            f"This command would use the voice library {mine}, but the Voices service on this DGX Spark keeps its "
            f"voices in {theirs}, and only the service changes voices here. Leave out --library (and "
            f"VOICES_LIBRARY), or give {theirs}."
        )
    if out_dir is not None:
        mine, theirs = out_dir.expanduser().resolve(strict=False), Path(service.outputs).resolve(strict=False)
        if mine != theirs:
            raise InvalidInputError(
                f"This command would save to {mine}, but the Voices service on this DGX Spark saves renders to "
                f"{theirs}. Leave out --out-dir, or give {theirs}."
            )
    return Remote(client, service, Follower(client, say))


def _parsed[T](model: type[T] | TypeAdapter[T], content: bytes) -> T:
    adapter = model if isinstance(model, TypeAdapter) else TypeAdapter(model)
    try:
        return adapter.validate_json(content)
    except ValidationError as error:
        raise ServiceControlError(
            f"The Voices service answered with something this command cannot read: {error}"
        ) from None
