# Voices Architecture

## Canonical product shape

`voices` is a local-first studio with one durable voice library.

- Public/machine contract: `voices` CLI
- Guided studio: `voices ui`
- Library: `~/.voices`
- Outputs: `./outputs`

The loop creates/imports a reference through `design`, `clone` or `record`, reviews it, auditions lines and exports WAV/JSON provenance.

`voices.edge` owns the studio's HTTP listener on `127.0.0.1`, `web/` browser rendering, and `voices ui` launch. No hosted API or alternate persistence exists; a public hostname reaches the listener only through a local proxy that `--public-origin` names. Optional DGX compute reuses workflows/store over existing SSH, never replacing the product.

## Runtime compatibility and source contracts

Python manifests/lock and `web/package.json`/`web/pnpm-lock.yaml` own dependency selections.

- External consumers invoke the single installed `voices` CLI and share the standard Hugging Face cache, owning no second checkout, Python/venv, model cache, provisioner or fallback.
- `voices.adapter.model_snapshot` resolves full 40-hex revisions, never mutable `refs/main`. `voices.catalog` owns each home's pinned checkpoints; only the Mac's accept another full commit. Render and align permit explicit revisions; transcribe requires one. Design and clone/record STT use the pins.
- `mlx_qwen` loads the resolved snapshot, supplying Base `text/ref_audio/ref_text/lang_code` or VoiceDesign `text/instruct/language`. `_collect_audio` exhausts all generator chunks and post-yield cleanup under `serialized_mlx_runtime()`. Loading, generation, STT, alignment and cache clearing share that process-global lock.
- Base consumes captured bytes and clears the weak upstream ICL cache under that lock; [performance identity](docs/performance-identity.md) owns the capture/decoder/cache contract.
- `mlx_stt` maps audio-only `STTOutput`; `mlx_align` estimates supplied-text times, not spoken-content verification. Its snapshot loads with `strict=True, model_type="qwen3_forced_aligner"`; config otherwise dispatches to ASR. No tokenizer monkeypatch, separate `mlx-lm`, or parallel MLX path.
- `voices.runtime_identity.RuntimeIdentity` owns runtime/source provenance. The digest covers installed Python bytes observed before generation, not Git or previously imported bytecode. Package identity covers the home's selected dependencies, not the whole environment. Historical unknowns remain unknown.
- Typer vendors Click: `cli_entrypoint` handles Typer's own exception classes, not standalone Click's. `cli_json`/`cli_support` separate JSON stdout from diagnostics.
- Native pnpm `packageManager` and `devEngines.runtime` select the web runtime without replacing ambient tools.
- Free CLI capture has one lexical owner, `ffmpeg_audio.free_recording`: cooperative stop, forced retirement when necessary, child collection and pipe closure precede every exit. EOF/interrupt abort only after cleanup; a forced or failed stop never enters review. Guided capture retains `subprocess.run` ownership.
## Boundary owners

| Boundary | Owner | Contract |
| --- | --- | --- |
| CLI ingress | `voices.cli`, `voices.cli_{diagnostics,library,speech,create,clone,outputs,record,edge,align,transcribe,jobs,spark,engine}` | Typer args and global output mode enter workflows and return human or JSON output; `voices.cli` owns the root app, feature modules add commands, `cli_edge` the read-only `edge get` probe. On a DGX Spark, the service's clients ([Spark CLI](docs/spark-cli.md)). |
| CLI JSON envelope | `voices.cli_json` | Owns `--json`, stdout JSON, and product-error envelopes. |
| CLI human helpers | `voices.cli_{support,review}` | Own terminal rendering, playback, prompts, transcript approval, and human exits. |
| Local HTTP ingress | `voices.edge.{app,listener_gate,local_admission}` | Own admission, response headers, body caps, upload slots and space, browser JSON contracts and errors. |
| Studio orchestration | `voices.edge.{service,job_routes,job_views,studio_jobs,storage}` | Own edge contracts, job routes/views, the Studio job store and request-scoped upload attempts. |
| Browser studio | `web/src` | Owns launchpad, voice rail, audition workbench, Audition Board, transport/inspector, creation sheet, and palettes; [hook owners](#cli-projection-contracts) split its state. |
| Studio bundle | `voices.studio_bundle`, `pyproject.toml` build targets | Select installed `voices/web_dist` or editable `web/dist`; package generated assets in wheel and sdist. Missing assets fail before launch; runtime never builds them. |
| Engine and MLX adapters | `voices.domain.engine_contracts`, `voices.{catalog,checkpoints}`, `voices.engines`, `voices.adapter.{mlx_engine,mlx_runtime,mlx_qwen,mlx_stt,mlx_align,model_snapshot}` | Workflows reach models only through `Engine` and the home's catalogue. `home_engine()` is the Mac's `MlxEngine`, refused on a Spark; it alone calls the adapters, which own snapshot resolution, serialized inference and typed outputs. |
| Optional compute | `voices.compute`, `voices.cli_compute`, `voices.adapter.dgx_{compute,worker,engine}` | Four complete-result operations over SSH, explicit selection, actual CUDA provenance, exact owned custody/settlement; no fallback/replay or provisioning. [Audio/compute](docs/audio-inference.md#optional-dgx-compute) owns inputs, custody and settlement. |
| Home | `voices.home`, `pyproject.toml` markers | Only `current_home()` maps the machine to `mac` (darwin arm64) or `spark` (Linux aarch64), else refuses; no switch. MLX, mlx-audio and Transformers are Mac-only; MLX adapters import them in calls, so all modules import on Spark. |
| Runtime identity | `voices.runtime_identity` | Own each home's selected dependency and source-byte identity, shared by doctor and generation-time provenance. |
| Alignment contract | `voices.domain.alignment_contracts` | Own audio/text/model identity, word timings, and explicit non-verification semantics. |
| Transcription contract | `voices.domain.{transcription_contracts,audio_contracts}` | Recognized text/model/runtime; shared audio identity. No library writes. |
| Audio adapter | `voices.adapter.ffmpeg_audio` | Owns import normalization, bounded upload decoding and FFmpeg microphone capture. |
| Stores | `voices.store.{library_store,output_store,publication}` | Read and locate schema-v2 voices and renders; `publication` makes every write and delete. |
| Workflows | `voices.workflow.{design_voice,clone_voice,synthesize_voice,align_speech,transcribe_speech}` | Own design, clone review/save (uploads via the bounded decoder), synthesis, supplied-text alignment, and independent audio-only recognition. |
| Spark worker | `voices.spark_worker.{protocol,main,engines}`, `voices.spark.{engine_*,worker_{process,group,root}}` | The DGX Spark's one Torch process: stdlib-only, run by path on its [engine](docs/spark-engine.md), never importing Voices. [Worker](docs/spark-worker.md) owns its barrier, frames, files, exits, supervision. |
| Spark GPU slot, lane | `voices.spark.{slot_cli,grant,memory,handover,lane*,worker_engine}` | One grant, one worker over `gpu-slot`: recorded before its ask, kept until `released`; `SlotUncertain` never admits or releases; the worker starts once admitted, is reaped before release. [Slot](docs/spark-slot.md), [lane](docs/spark-lane.md). |
| Spark service | `voices.spark.{service*,unit,places,client,follow,remote,systemctl,doctor}`, `voices.cli_service` | A Spark's Studio, not `ui`: `voices serve` under systemd, settling any recorded grant first. [Service](docs/spark-service.md). |
| Jobs | `voices.jobs.{model,kind,stages,review,recognition,takes,store,book,*runner,lane}` | Each home's one FIFO queue, one stage at a time on its `Engine` (on a Spark through a `Lane`). Speech references are captured at submit; each stage publishes once as `<job>.<stage>`, a kept take once per purpose. [Jobs](docs/jobs.md) owns states, cancel, takes and recovery. |
| Operator skill | `skills/voices-local-studio` | One canonical skill for portable/Claude plugins and explicit standalone sync; dev/release proof stays in docs/devtools. |
| Public archives | `devtools/export_public.py`, `devtools/public-source-files.txt` | Export only named regular blobs from HEAD, excluding history, local state, historical release records and unadmitted media. |
| Codex projection | `.codex/environments/environment.toml` | Owns app top-bar setup (bundle before `uv sync`), build, gate and safe zero-argument CLI actions, not another API; [Development](README.md#development) lists them and `tests/test_codex_environment.py` checks them. |

## Operator skill package

Root `plugin.json` and `.claude-plugin/plugin.json` discover the same
`skills/voices-local-studio` package. It resolves the installed CLI through PATH
and scripts relative to its host-provided root, not a personal checkout. The
gate validates source independently of installed guidance; `devtools/sync_skill.py`
owns explicit standalone parity/sync, including modes and metadata, ignoring
regular `.DS_Store`. Plugin removal preserves CLI, models and user assets.
`PLUGIN.md` and `devtools/README.md` own packaging and installation details.

## Persisted contracts

### Voice library root

- Default library path: `~/.voices`
- Override precedence: `--library` > `VOICES_LIBRARY` > default. Every CLI/UI ingress expands `~` and resolves the selected root to one absolute local path before reads, writes, or JSON path projection.
- `voice_id` grammar: `^[a-z0-9]+(?:[-_][a-z0-9]+)*$`

### Per-voice layout

`voice.json` stores schema v2 fields: `id`, `name`, `created_at`, `language`, `base_model_id`, `reference_text`, `reference_sha256`, and `source`. Design sources store `kind="design"`, `model_id`, `instruct` and generation-time `model_revision`/`runtime`, null when unknown; clone sources store only `kind="clone"`.

The disk contract owns `reference.wav` and `reference.txt`. `voice.json` does not duplicate those fixed filenames.

Every non-hidden library entry is a real voice directory, never skipped: a symlink, file or device at `~/.voices/<voice_id>` is corruption for reads and an invalid save, overwrite or delete target. Assets are regular files only. Missing assets, malformed metadata, mismatches, directories in place of files, or symlinked assets are corruption and fail closed.

`load_voice_snapshot` owns coherent descriptor-based capture through consumption; HTTP audition returns captured bytes too. See [performance identity](docs/performance-identity.md).

### Render output sidecar

Sidecars retain schema v2: `voice_id`, `created_at`, `language`, `base_model_id`, `text`, canonical WAV basename `output_audio`, `reference_voice_id`, `reference_sha256`, `reference_text_sha256`, `base_model_revision` and `runtime` generation-time identity. New drafts require the transcript digest, computed over the effective UTF-8 transcript. Older sidecars lacking them stay unchanged and read as unknown/null, never backfilled from the current environment.

No persisted output metadata stores fake relative paths back to the voice library.

Output basenames are `<timestamp>__<slug>`, with `-2`, `-3`, etc. for collisions, concurrent renders included. The store reserves WAV and JSON names together; an orphan sidecar is a collision, not overwriteable debris.

Sidecar names and `output_audio` must be matching canonical basenames. The output root, per-voice directory, and requested file must be real local paths; symlinks, non-directory owners, broken symlinks, and noncanonical artifact names fail closed.

### Publication

`voices.store.publication` makes every save, overwrite, delete, render and export. Under the root's `.publications/` lock it stages hidden `.<publication_id>.*` names, flushes them and journals `committing` (the commit point); one rename then installs a voice (an overwrite first moves the old aside, briefly leaving the id absent) or two no-clobber links show a render pair. Each publication and `recover()` finish committed work, undo the rest and refuse names they did not write; with `keep_receipt` a repeated id returns its first result. Its module docstrings give each exact sequence.

## CLI projection contracts

- `voices --json <command>` is the one machine surface. Success and product-domain failures emit one JSON document to stdout; progress, diagnostics, playback prompts and Rich output never share stdout. Collections return `items/count/limit`, reads canonical models/paths, writes `voice` or `artifact`/paths, and errors `error.code/message/exit_code`.
- `voices doctor` replaces readiness/status and never loads models. It reports `home`, `auth_required=false`, library precedence, effective library and voice count, output root, studio bundle and FFmpeg readiness, runtime identity (source SHA-256, selected package versions), and pinned MLX model IDs/revisions.
- Read/discovery commands are `languages`, filtered `list`, `resolve`, `show`, `outputs list`, and `outputs show`. `resolve` accepts exact id, exact display name, or one unambiguous fuzzy id/name/description match.
- Write/playback commands are `design`, `design-batch`, `render`, `say` and `delete`; all but `render` and `say` have dry runs; render writes a schema-v2 sidecar and WAV.
- `render --model-revision` pins a full 40-hex Base revision. `align` uses Qwen3-ForcedAligner for supplied-word times, never spoken-content verification. `transcribe` requires WAV, public language and explicit ASR revision, recognizing without supplied text. [Existing-audio inference](docs/audio-inference.md) owns their JSON fields, shared audio identity, validation, dependencies and claim limits.
- Clone import is explicit: `clone review --audio ... --review-out review.json` writes review JSON plus normalized WAV; `clone save --review ... --id ... --name ...` is the only CLI step persisting an imported clone review.
- `record` is interactive FFmpeg `avfoundation` microphone capture and saves a normal clone voice after transcript/playback review. `record plan` is the non-interactive script/timing/stop-rule read; JSON mode does not start capture.
- `ui` is the studio on `127.0.0.1`. Its engine work runs as [jobs](docs/jobs.md#the-studio-on-jobs) kept across restarts, one Studio per library/outputs pair; board positions are ephemeral. Closing a panel or switching voice cancels its jobs; a publication under way finishes. Reconcile library state before replaying an interrupted save.
- Browser state is split by owner: `useStudioController` composes bootstrap, selection, freshness and creation flows; `usePerformanceSession` owns stage preview/compare/export occurrences; `useAudioSession` owns playback and enters `playing` only after `HTMLAudioElement.play()` resolves; `useAuditionBoard` owns session-only performance cards, attempts, stale/render state, exports and positions; `useRecorder` owns microphone acquisition, capture, metering, timers and cleanup, consumed by `RecordPane`; `lib/jobs` and `useReviewJob` own job submit, watch and cancel; `studioControllerTypes` owns the envelope. `StudioShell` owns composition only: no network, audio, capture, or persistence decisions.
- [Performance identity](docs/performance-identity.md) owns browser freshness, target coverage, attempt/export identity and preconditions.
- Each recorder permission request has one capture identity. Reset/unmount invalidates it; a late stream is stopped before encoder/meter setup, and a late rejection cannot replace newer state. Cleanup detaches recorder callbacks, stops an active encoder, retires every track, and closes the audio context. The browser cannot dismiss a pending operating-system permission prompt.
- `RecordPane` consumes captured bytes only after transcript review succeeds. Failure retains the same Blob for explicit review retry or download, without new capture. Reset/close discards that unsaved panel-local take; it is not crash recovery. Capture language/mode/script are locked while permission, capture or retained-take processing is active.
- CLI `render` and studio **Render export** without a preview synthesize a new performance. **Save preview**, board **Save clip** and **Save compared clips** publish the auditioned take with its generation-time draft once; repeats, even after a restart, return that pair. A take no longer kept fails without resynthesis. Partial compare saves retain successful downloads and allow retry.
- Human `list` renders `id`, `lang`, `source`, `desc` (empty: how to make a voice); `show` adds derived description/source/path fields.

## Canonical audio review path

All non-design ingress uses `voices.workflow.clone_voice` for review/save;
[the audio contract](docs/audio-inference.md#capture-and-review) owns policies,
minimums and the single save of a reviewed take. Optional compute does not change this path.

## Local HTTP contracts

`voices.edge.app` owns local HTTP validation and maps runtime failures into JSON error envelopes. Engine work runs on the job runner's thread, route FFmpeg/filesystem work in Starlette's threadpool; MLX work takes the process-global `mlx_runtime` lock.

`listener_gate` wraps every layer, FastAPI's error handler included, so admission, response headers, body caps and upload space apply to every connection before any route, lookup or body read. The listener binds `127.0.0.1` and ignores forwarding headers. `/api` refuses any `Sec-Fetch-Site` but `same-origin`/`none` on every route, `same-site` included. [Local admission](docs/performance-identity.md#local-http-admission) owns the full rules; [capture](docs/audio-inference.md#browser-uploads) owns upload caps, slots, spool budget, attempts and decoding. Validation and parser 400s share the browser envelope.

Read routes expose UI config, ordered voice summaries and detail, reference audio and outputs pairs.

Preview stages carry effective `input`; browser requests carry reference/model preconditions, checked at submit, before inference (stage `input_conflict`). A compare is one preview job, a stage per voice; one voice's failure keeps the others. The exact wire contract is in [performance identity](docs/performance-identity.md).

[Job routes](docs/jobs.md#the-studio-on-jobs) own preview/compare, render, design, prompt-pack and review runs, plus once-only take export and clone save; deletion stays direct. Export uses render's publisher. `record_free` review enforces its minimum before save.
