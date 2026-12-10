"""The Studio's job routes: submit engine work, watch it, cancel it, play and publish what it produced.

- ``POST /api/jobs/{kind}`` queues a ``preview``, ``render`` or ``design`` job from ``{client_key, request}``;
  ``POST /api/jobs/review`` queues a review from an uploaded take, and ``POST /api/jobs/transcribe`` or ``align``
  a recognition or an alignment of an uploaded clip (multipart). Each answers 202 with the job's view; the same
  client key and request return the job already made.
- ``GET /api/jobs/{id}`` returns a job's view; with ``wait`` (at most 25 seconds) it answers once the job ends or
  its ``revision`` differs from the one given. ``GET /api/jobs`` lists kept jobs (``active=true``: those not
  ended); with ``watch=<id>:<revision>,...`` and ``wait`` it answers once any watched job changed, so one request
  watches all of a page's jobs. Either wait also answers once the queue's pause differs from ``stalled``, whether
  the caller last saw it paused: a pause records nothing, so no revision shows it. With ``client_key`` it lists
  the one job that key made, or none, and makes none: a caller whose submit got no answer learns whether it landed.
- A submit whose caller has left by the time it would be queued (asked in its key's turn) queues nothing, so a
  lookup of the key either finds the job or no job is ever made by that request.
- ``POST /api/jobs/{id}/cancel`` cancels a job, holding the cancel (``cancel_held``) while the store cannot record
  it; ``GET .../stages/{i}/audio`` plays a stage's WAV; ``POST .../stages/{i}/export`` saves a preview take to the
  outputs once; ``POST /api/clone/save`` saves a finished review's take as a voice once.
- ``GET /api/service`` says what serves the Studio, how its queue stands and which kept job folders it cannot act
  on; ``POST /api/service/release`` asks the home to give its accelerator back once idle (nothing on the Mac).

A request whose change the store cannot record (a full disk) is refused with 503 ``JobStoreUnwritableError`` and
changes nothing; it may be sent again once the store can write.

Waits poll the runner from the event loop, so watching browsers hold no worker thread, and end when the browser
leaves. A view is shaped from the runner's memory alone (``voices.edge.job_views``), so answering or waiting never
reads the library or the outputs on the event loop.
"""

import asyncio
import re
from collections.abc import Callable
from typing import Literal

from fastapi import APIRouter, File, Form, Request, Response, UploadFile, status
from starlette.concurrency import run_in_threadpool

from voices import __version__, config
from voices.domain.errors import InvalidInputError
from voices.edge.contracts import (
    CloneReviewForm,
    CloneSaveRequest,
    HeardForm,
    JobProblemView,
    QueueStallView,
    QueueView,
    RenderArtifact,
    ServiceView,
    VoiceDetail,
)
from voices.edge.file_response import bytes_response
from voices.edge.job_views import JobSubmission, JobView, job_views
from voices.edge.service import (
    StudioContext,
    decode_heard_upload,
    decode_review_upload,
    export_preview_take,
    save_reviewed_take,
)
from voices.home import current_home
from voices.jobs.book import utc_clock
from voices.jobs.model import Job
from voices.jobs.stages import DesignJob, PreviewJob, RenderJob

REVIEW_JOB_PATH = "/api/jobs/review"
TRANSCRIBE_JOB_PATH = "/api/jobs/transcribe"
ALIGN_JOB_PATH = "/api/jobs/align"
ALIGN_TEXT_MAX_BYTES = 256 * 1024  # The supplied text of one clip of at most MAX_UPLOAD_AUDIO_SECONDS.
MAX_WAIT_SECONDS = 25.0
POLL_SECONDS = 0.1
DISCONNECT_CHECK = 5.0  # A shut-down event loop never answers whether the caller left.
UPLOAD_FIELD_MAX_BYTES = 64 * 1024
_WATCHED = re.compile(r"([0-9a-f]{32}):(\d{1,15})")  # A revision grows by voices.jobs.book.GAP at each start.


def job_router(context: StudioContext, source_sha256: str, public_origin: str | None = None) -> APIRouter:
    """Build the job routes over one Studio's runner; ``source_sha256`` names the source this process loaded and
    ``public_origin`` the one public origin its listener admits."""
    router = APIRouter()
    runner = context.runner

    def views(selected: list[Job]) -> list[JobView]:
        return job_views(runner.jobs(), selected, utc_clock(), runner.stall, runner.held)  # Reads no file.

    def paused_otherwise(stalled: bool | None) -> bool:
        """Whether the queue's pause is no longer what the caller last saw."""
        return stalled is not None and (runner.stall is not None) != stalled

    @router.post(
        REVIEW_JOB_PATH,
        status_code=status.HTTP_202_ACCEPTED,
        form_limits={"max_files": 1, "max_fields": 6, "max_part_size": UPLOAD_FIELD_MAX_BYTES},
    )
    async def submit_review(
        request: Request,
        audio: UploadFile = File(...),
        client_key: str = Form(...),
        language: str = Form(config.DEFAULT_LANGUAGE),
        review_policy: Literal["import", "record_guided", "record_free"] = Form("import"),
        transcript: str | None = Form(None),
        name: str | None = Form(None),
        voice_id: str | None = Form(None),
    ) -> JobView:
        form = CloneReviewForm(
            client_key=client_key,
            language=language,
            review_policy=review_policy,
            transcript=transcript,
            name=name,
            voice_id=voice_id,
        )
        review, take = await run_in_threadpool(decode_review_upload, context, audio, form)
        job = await run_in_threadpool(
            runner.submit, review, client_key=form.client_key, attachment=take, waiting=_still_waiting(request)
        )
        return views([job])[0]

    async def submit_heard(request: Request, audio: UploadFile, form: HeardForm, kind: str) -> JobView:
        heard, decoded = await run_in_threadpool(decode_heard_upload, context, audio, form, kind)
        job = await run_in_threadpool(
            runner.submit, heard, client_key=form.client_key, attachment=decoded, waiting=_still_waiting(request)
        )
        return views([job])[0]

    @router.post(
        TRANSCRIBE_JOB_PATH,
        status_code=status.HTTP_202_ACCEPTED,
        form_limits={"max_files": 1, "max_fields": 3, "max_part_size": UPLOAD_FIELD_MAX_BYTES},
    )
    async def submit_transcribe(
        request: Request,
        audio: UploadFile = File(...),
        client_key: str = Form(...),
        language: str = Form(...),
        model_revision: str = Form(...),
    ) -> JobView:
        form = HeardForm(client_key=client_key, language=language, model_revision=model_revision)
        return await submit_heard(request, audio, form, "transcribe")

    @router.post(
        ALIGN_JOB_PATH,
        status_code=status.HTTP_202_ACCEPTED,
        form_limits={"max_files": 1, "max_fields": 4, "max_part_size": ALIGN_TEXT_MAX_BYTES},
    )
    async def submit_align(
        request: Request,
        audio: UploadFile = File(...),
        client_key: str = Form(...),
        language: str = Form(...),
        text: str = Form(...),
        model_revision: str | None = Form(None),
    ) -> JobView:
        form = HeardForm(client_key=client_key, language=language, model_revision=model_revision, text=text)
        return await submit_heard(request, audio, form, "align")

    @router.post("/api/jobs/{kind}", status_code=status.HTTP_202_ACCEPTED)
    async def submit(
        request: Request, kind: Literal["preview", "render", "design"], submission: JobSubmission
    ) -> JobView:
        job_request = _json_request(kind, submission.request)
        job = await run_in_threadpool(
            runner.submit, job_request, client_key=submission.client_key, waiting=_still_waiting(request)
        )
        return views([job])[0]

    @router.get("/api/jobs")
    async def jobs(
        request: Request,
        active: bool = False,
        watch: str | None = None,
        wait: float = 0.0,
        stalled: bool | None = None,
        client_key: str | None = None,
    ) -> list[JobView]:
        if client_key is not None:
            if watch is not None:
                raise InvalidInputError("Look a job up by client_key or watch jobs, not both at once.")
            found = await run_in_threadpool(runner.keyed, client_key)
            return [] if found is None else views([found])
        if watch is None:
            return views(runner.jobs(active=active))
        watched = _parse_watch(watch)
        deadline = asyncio.get_running_loop().time() + _wait_seconds(wait)
        while True:
            kept = {job.id: job for job in runner.jobs() if job.id in watched}
            changed = len(kept) < len(watched) or any(kept[id_].revision != rev for id_, rev in watched.items())
            if changed or paused_otherwise(stalled) or not await _keep_waiting(request, deadline):
                return views(list(kept.values()))

    @router.get("/api/jobs/{job_id}")
    async def job(
        request: Request, job_id: str, wait: float = 0.0, revision: int | None = None, stalled: bool | None = None
    ) -> JobView:
        deadline = asyncio.get_running_loop().time() + _wait_seconds(wait)
        while True:
            current = runner.get(job_id)
            moved = current.ended or (revision is not None and current.revision != revision)
            if moved or paused_otherwise(stalled) or not await _keep_waiting(request, deadline):
                return views([current])[0]

    @router.post("/api/jobs/{job_id}/cancel")
    async def cancel(job_id: str) -> JobView:
        return views([await run_in_threadpool(runner.cancel, job_id)])[0]

    @router.get("/api/jobs/{job_id}/stages/{index}/audio")
    async def stage_audio(job_id: str, index: int, request: Request) -> Response:
        audio = await run_in_threadpool(runner.stage_audio, job_id, index)
        return bytes_response(audio, "audio/wav", request.headers.get("range"))

    @router.post("/api/jobs/{job_id}/stages/{index}/export")
    async def export(job_id: str, index: int) -> RenderArtifact:
        return await run_in_threadpool(export_preview_take, context, job_id, index)

    @router.post("/api/clone/save")
    async def clone_save(request: CloneSaveRequest) -> VoiceDetail:
        return await run_in_threadpool(save_reviewed_take, context, request)

    def service() -> ServiceView:
        kept, stall, problems = runner.jobs(), runner.stall, runner.problems
        return ServiceView(
            home=current_home(),
            version=__version__,
            source_sha256=source_sha256,
            library=str(context.library),
            outputs=str(context.out_dir),
            queue=QueueView(
                waiting=sum(job.state == "queued" for job in kept),
                running=sum(job.state in ("running", "publishing") for job in kept),
                ended=sum(job.ended for job in kept),
                stalled=None if stall is None else QueueStallView(since=stall.since, text=stall.text),
                cancels_held=len(runner.held),
                problems=[JobProblemView(folder=str(problem.folder), text=problem.text) for problem in problems],
            ),
            public_origin=public_origin,
        )

    @router.get("/api/service")
    async def service_view() -> ServiceView:
        return await run_in_threadpool(service)

    @router.post("/api/service/release")
    async def release() -> ServiceView:
        await run_in_threadpool(runner.release_now)
        return await run_in_threadpool(service)

    return router


def _still_waiting(request: Request) -> Callable[[], bool]:
    """Ask, from the worker thread that holds a client key's turn, whether the caller still waits for this answer:
    the question runs on the event loop that owns the connection, and no answer in time counts as gone."""
    loop = asyncio.get_running_loop()

    def waiting() -> bool:
        asked = asyncio.run_coroutine_threadsafe(request.is_disconnected(), loop)
        try:
            return not asked.result(DISCONNECT_CHECK)
        except TimeoutError:
            asked.cancel()
            return False

    return waiting


def _json_request(kind: str, request: dict[str, object]) -> PreviewJob | RenderJob | DesignJob:
    if kind == "preview":
        return PreviewJob.model_validate(request)
    if kind == "render":
        return RenderJob.model_validate(request)
    return DesignJob.model_validate(request)


async def _keep_waiting(request: Request, deadline: float) -> bool:
    """Sleep one poll unless the wait is over or the browser left; False ends the wait."""
    if asyncio.get_running_loop().time() >= deadline or await request.is_disconnected():
        return False
    await asyncio.sleep(POLL_SECONDS)
    return True


def _wait_seconds(wait: float) -> float:
    if not 0 <= wait <= MAX_WAIT_SECONDS:
        raise InvalidInputError(f"wait is 0 to {MAX_WAIT_SECONDS:.0f} seconds.")
    return wait


def _parse_watch(watch: str) -> dict[str, int]:
    """Read ``<job id>:<revision>`` pairs, comma separated."""
    pairs = [_WATCHED.fullmatch(item) for item in watch.split(",")]
    if not pairs or len(pairs) > 256 or any(pair is None for pair in pairs):
        raise InvalidInputError("watch lists 1 to 256 '<job id>:<revision>' pairs, comma separated.")
    return {pair.group(1): int(pair.group(2)) for pair in pairs if pair is not None}
