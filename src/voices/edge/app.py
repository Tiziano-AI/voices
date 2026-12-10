"""The Studio's local HTTP app: the bundled page, library and outputs reads, prompt-pack parsing, saving a reviewed
take sent as a file, and the job routes.

Engine work reaches the Studio only as jobs (``voices.edge.job_routes``); the app owns the runner's lifetime.
"""

import threading
import webbrowser
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

import uvicorn
from fastapi import FastAPI, File, Form, Request, Response, UploadFile, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException
from starlette.types import ASGIApp

import voices
from voices import config
from voices.compute import LOCAL_COMPUTE, ComputeSelection
from voices.domain.engine_contracts import Engine
from voices.domain.errors import VoicesError
from voices.edge.contracts import (
    CloneFileForm,
    OutputDownloadTarget,
    PromptPackForm,
    PromptPackRow,
    RenderArtifact,
    UiConfigResponse,
    VoiceDetail,
)
from voices.edge.errors import edge_payload_for_error, edge_status_for_error
from voices.edge.file_response import OpenedFileResponse
from voices.edge.job_routes import (
    ALIGN_JOB_PATH,
    REVIEW_JOB_PATH,
    TRANSCRIBE_JOB_PATH,
    UPLOAD_FIELD_MAX_BYTES,
    job_router,
)
from voices.edge.listener_gate import GatePolicy, ListenerGate, UploadRoute
from voices.edge.local_admission import LISTEN_HOST, PublicOrigin
from voices.edge.service import (
    StudioContext,
    delete_voice,
    list_outputs,
    list_voice_summaries,
    load_voice_detail,
    parse_prompt_pack,
    reference_audio_bytes,
    save_clone_file,
)
from voices.edge.storage import StudioSpool
from voices.edge.studio_jobs import hold_studio_jobs
from voices.home import current_home
from voices.jobs.kind import StageContext
from voices.jobs.lane import Lane
from voices.jobs.runner import JobRunner
from voices.jobs.store import JobStore
from voices.jobs.takes import JobLimits
from voices.runtime_identity import source_sha256
from voices.store.output_store import open_output_file
from voices.studio_bundle import resolve_web_dist
from voices.workflow.clone_voice import upload_decoded_max_bytes
from voices.workflow.synthesize_voice import speech_checkpoints
from voices.workflow.transcribe_speech import upload_16k_max_bytes


@dataclass(frozen=True, slots=True)
class LaunchOptions:
    """Resolved options for the studio launcher; the listener always binds 127.0.0.1."""

    port: int
    open_browser: bool
    public_origin: PublicOrigin | None = None


PROMPT_PACK_PATH = "/api/design/pack"
CLONE_FILE_PATH = "/api/clone/save-file"
JSON_BODY_MAX_BYTES = 1024 * 1024
UPLOAD_FORM_ALLOWANCE_BYTES = 1024 * 1024


def studio_url(port: int) -> str:
    """Build the local browser URL of the listener on one port."""
    return f"http://{LISTEN_HOST}:{port}"


@asynccontextmanager
async def _edge_lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Run the Studio's job queue while the app serves, and remove its temporary folder after."""
    context = app.state.context
    try:
        context.runner.start()
        yield
    finally:
        context.close()


class StudioApp(FastAPI):
    """The studio's app: no interactive API pages, and the listener gate wrapped around every other layer.

    Middleware added with ``add_middleware`` sits inside FastAPI's error handler, whose 500 would then leave
    without the gate's headers; wrapping the built stack keeps the gate first and last on every connection.
    """

    def __init__(self, gate: GatePolicy) -> None:
        self._gate_policy = gate
        super().__init__(
            title="voices studio", lifespan=_edge_lifespan, docs_url=None, redoc_url=None, openapi_url=None
        )

    def build_middleware_stack(self) -> ASGIApp:
        """Put the listener gate outside FastAPI's own middleware."""
        return ListenerGate(super().build_middleware_stack(), self._gate_policy)


def _gate_policy(public_origin: PublicOrigin | None) -> GatePolicy:
    """Bind the gate to the configured body caps, upload slots and spool budget."""
    upload_body_max = config.MAX_UPLOAD_BYTES + UPLOAD_FORM_ALLOWANCE_BYTES
    too_large = f"Upload exceeds the {config.MAX_UPLOAD_BYTES // (1024 * 1024)} MiB local limit."
    return GatePolicy(
        public=public_origin,
        body_max=JSON_BODY_MAX_BYTES,
        uploads={
            REVIEW_JOB_PATH: UploadRoute(upload_body_max, too_large, decoded_max=upload_decoded_max_bytes()),
            CLONE_FILE_PATH: UploadRoute(upload_body_max, too_large, decoded_max=upload_decoded_max_bytes()),
            TRANSCRIBE_JOB_PATH: UploadRoute(upload_body_max, too_large, decoded_max=upload_16k_max_bytes()),
            ALIGN_JOB_PATH: UploadRoute(upload_body_max, too_large, decoded_max=upload_16k_max_bytes()),
            PROMPT_PACK_PATH: UploadRoute(upload_body_max, too_large),
        },
        max_uploads=config.MAX_CONCURRENT_UPLOADS,
        spool_budget=config.MAX_UPLOAD_SPOOL_BYTES,
    )


def _handle_domain_error(error: VoicesError) -> JSONResponse:
    """Project one domain error into the browser HTTP surface."""
    return JSONResponse(
        status_code=edge_status_for_error(error),
        content=edge_payload_for_error(error).model_dump(mode="json"),
    )


def _validation_response(error: RequestValidationError | ValidationError) -> JSONResponse:
    """Normalize FastAPI validation failures into the browser error envelope."""
    details: list[str] = []
    for line in str(error).splitlines():
        stripped = line.strip()
        if stripped:
            details.append(stripped)
    detail = "; ".join(details) if details else "Invalid request."
    return JSONResponse(status_code=400, content={"error_code": "RequestValidationError", "detail": detail})


def create_edge_app(
    *,
    library: Path,
    out_dir: Path,
    engine: Engine,
    job_root: Path,
    web_dist: Path | None = None,
    compute: ComputeSelection = LOCAL_COMPUTE,
    public_origin: PublicOrigin | None = None,
    spool_parent: Path | None = None,
    limits: JobLimits = JobLimits(),
    lane: Lane | None = None,
) -> FastAPI:
    """Create the Studio app for one library and outputs folder, whose jobs live under ``job_root``.

    Building the app recovers the jobs a previous Studio left there; the app runs them while it serves, through
    ``lane`` on the DGX Spark (the Mac's engine runs in this process).
    """
    app = StudioApp(_gate_policy(public_origin))
    runner = JobRunner(JobStore(job_root), StageContext(engine, library, out_dir, compute), lane, limits=limits)
    context = StudioContext(runner=runner, spool=StudioSpool.open(spool_parent))
    app.state.context = context
    checkpoints = speech_checkpoints(engine, compute)

    @app.exception_handler(VoicesError)
    async def handle_voices_error(_request: object, error: VoicesError) -> JSONResponse:
        return _handle_domain_error(error)

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(_request: object, error: RequestValidationError) -> JSONResponse:
        return _validation_response(error)

    @app.exception_handler(ValidationError)
    async def handle_pydantic_validation_error(_request: object, error: ValidationError) -> JSONResponse:
        return _validation_response(error)

    @app.exception_handler(status.HTTP_400_BAD_REQUEST)
    async def handle_bad_request(_request: object, error: HTTPException) -> JSONResponse:
        """Keep upstream form-parser rejections in the browser error envelope."""
        return JSONResponse(
            status_code=error.status_code,
            content={"error_code": "RequestValidationError", "detail": error.detail},
            headers=error.headers,
        )

    @app.exception_handler(status.HTTP_413_CONTENT_TOO_LARGE)
    async def handle_too_large(_request: object, error: HTTPException) -> JSONResponse:
        """Answer a body the gate counted past its cap in the same envelope as its refusal of a declared one."""
        return JSONResponse(status_code=413, content={"error_code": "RequestTooLarge", "detail": error.detail})

    @app.get("/api/ui-config", response_model=UiConfigResponse)
    async def ui_config() -> UiConfigResponse:
        model, revision = checkpoints.model("base")
        return UiConfigResponse(
            home=current_home(), base_model_id=model, base_model_revision=revision, compute_backend=compute.backend
        )

    @app.get("/api/voices")
    async def voices_list() -> list[dict[str, object]]:
        summaries = await run_in_threadpool(list_voice_summaries, context.library)
        return [summary.model_dump(mode="json") for summary in summaries]

    @app.get("/api/voices/{voice_id}")
    async def voice_detail(voice_id: str) -> dict[str, object]:
        detail = await run_in_threadpool(load_voice_detail, context.library, voice_id)
        return detail.model_dump(mode="json")

    @app.get("/api/voices/{voice_id}/reference-audio")
    async def voice_reference_audio(voice_id: str) -> Response:
        audio = await run_in_threadpool(reference_audio_bytes, context.library, voice_id)
        return Response(
            content=audio,
            media_type="audio/wav",
            headers={"Content-Disposition": f'attachment; filename="{voice_id}-reference.wav"'},
        )

    @app.get("/api/outputs")
    async def outputs_list(voice: str, name: str | None = None) -> list[RenderArtifact]:
        return await run_in_threadpool(list_outputs, context.out_dir, voice, name)

    @app.get("/api/outputs/{voice_id}/{filename}")
    async def output_file(voice_id: str, filename: str, request: Request) -> Response:
        target = OutputDownloadTarget(voice_id=voice_id, filename=filename)
        fd, size = await run_in_threadpool(open_output_file, context.out_dir, target.voice_id, target.filename)
        media_type = "application/json" if target.filename.endswith(".json") else "audio/wav"
        range_header = request.headers.get("range")
        return OpenedFileResponse(fd, size, media_type=media_type, filename=target.filename, range_header=range_header)

    @app.post(PROMPT_PACK_PATH, form_limits={"max_files": 1, "max_fields": 3, "max_part_size": UPLOAD_FIELD_MAX_BYTES})
    async def prompt_pack(
        file: UploadFile = File(...),
        language: str = Form(config.DEFAULT_LANGUAGE),
        text: str | None = Form(None),
        overwrite: bool = Form(False),
    ) -> list[PromptPackRow]:
        form = PromptPackForm(language=language, text=text, overwrite=overwrite)
        return await run_in_threadpool(parse_prompt_pack, context, file, form)

    @app.post(CLONE_FILE_PATH, form_limits={"max_files": 1, "max_fields": 5, "max_part_size": UPLOAD_FIELD_MAX_BYTES})
    async def clone_save_file(
        audio: UploadFile = File(...),
        voice_id: str = Form(...),
        name: str = Form(...),
        transcript: str = Form(...),
        language: str = Form(...),
        overwrite: bool = Form(False),
    ) -> VoiceDetail:
        form = CloneFileForm(
            voice_id=voice_id, name=name, transcript=transcript, language=language, overwrite=overwrite
        )
        return await run_in_threadpool(save_clone_file, context, audio, form)

    @app.delete("/api/voices/{voice_id}", status_code=status.HTTP_204_NO_CONTENT)
    async def voice_delete(voice_id: str, generation: str, client_key: str) -> Response:
        await run_in_threadpool(delete_voice, context, voice_id, generation=generation, client_key=client_key)
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    origin = None if public_origin is None else public_origin.origin
    app.include_router(job_router(context, source_sha256(Path(voices.__file__).parent), origin))
    if web_dist is not None:
        app.mount("/", StaticFiles(directory=web_dist, html=True), name="studio")

    return app


def _open_browser(url: str) -> None:
    """Open the browser asynchronously after the edge server starts."""
    webbrowser.open(url)


def launch_edge_server(
    *, library: Path, out_dir: Path, launch: LaunchOptions, engine: Engine, compute: ComputeSelection = LOCAL_COMPUTE
) -> None:
    """Launch the bundled browser studio on 127.0.0.1, never trusting forwarding headers.

    The Studio holds its library and outputs folder's job store for as long as it runs; a second Studio on the
    same pair is refused rather than running the same jobs twice.
    """
    web_dist = resolve_web_dist()
    with hold_studio_jobs(library, out_dir) as job_root:
        app = create_edge_app(
            library=library,
            out_dir=out_dir,
            engine=engine,
            job_root=job_root,
            web_dist=web_dist,
            compute=compute,
            public_origin=launch.public_origin,
        )
        if launch.open_browser:
            opener = threading.Timer(interval=0.8, function=_open_browser, args=[studio_url(launch.port)])
            opener.daemon = True
            opener.start()
        uvicorn.run(app, host=LISTEN_HOST, port=launch.port, log_level="warning", proxy_headers=False)
