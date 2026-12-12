# Local product contract

Current operating authority:

- installed CLI: resolve `command -v voices`; do not assume an installation directory
- runtime evidence: `voices --json doctor`, including executable, source identity, selected dependency versions and the home's pinned models (a Mac's cache and default revisions; a DGX Spark's checkpoints, speech engine, service and `refusals`)
- explanatory source contracts: `README.md` and `ARCH.md` in the [Voices repository](https://github.com/Tiziano-AI/voices); the bundled references cover operating the installed product without a checkout
- external consumers use this one installed CLI and, on Mac, the standard shared Hugging Face cache (on DGX Spark, DGX's offline hub and locked Spark engine), never their own Voices source/Python/venv, duplicate cache or provisioner

Repository development commands are not an operating fallback. Report missing or mismatched installation; do not create a private replacement.

## Product shape

`voices` is a local-first voice studio with two native homes: Apple Silicon Mac
(Qwen3-TTS through MLX, loopback `voices ui`) and DGX Spark (loopback
`voices.service` with an isolated CUDA worker over `gpu-slot`).

- Canonical public surface: CLI
- Supporting edge: bundled FastAPI browser UI (`voices ui` on Mac; `voices.service` on DGX Spark)
- Default voice library: `~/.voices`
- Default output directory: `./outputs` on Mac; `~/.local/share/voices/outputs` on DGX Spark

Saved voices are reference assets, not trained models.

## Canonical commands

- global `--json`: machine-readable CLI mode; JSON goes to stdout and product-domain errors use the `error.code`, `error.message`, and `error.exit_code` envelope
- `doctor`: inspect local readiness, library source precedence, output root, studio bundle, FFmpeg, platform/runtime, configured model IDs/revisions and observed runtime identity without loading models
- `languages`: list supported language labels
- `list`: saved voices, filtered by `--language`, `--source`, `--query` and `--limit`
- `resolve`: turn an id, display name or unambiguous search text into one voice id
- `show`: one voice's full record, including its reference line
- `outputs list`, `outputs show`: inspect persisted render sidecars and WAV paths
- `design`: create one reference voice from a VoiceDesign description
- `design-batch`: create multiple design voices from `.jsonl` or `.txt` prompt files
- `clone review`: create a durable review handoff from imported audio and transcript or STT draft
- `clone save`: persist an operator-approved clone review as a saved voice
- `record plan`: on a Mac, inspect recording script, timing, and stop rule without using the microphone
- `record`: on a Mac, capture microphone audio and finish as a saved clone voice
- `say`: ephemeral playback through macOS speakers
- `render`: write a WAV plus JSON sidecar; `--model-revision` accepts a full 40-hex Base SHA (a DGX Spark only its pin)
- `align`: estimate supplied-text word times from existing audio, with model revision/runtime and explicit non-verification semantics
- `transcribe`: recognize an existing WAV with required public language and immutable ASR revision; return transcript and audio/model/runtime identity without capture, playback or library writes
- `ui`: serve the bundled local browser UI on Mac (refuses on DGX Spark, naming `voices service start`)
- `service install|start|stop|status|settle|uninstall`, `release`: manage `voices.service` and release an idle GPU on DGX Spark (refuse on Mac); the unit runs `voices serve`, which refuses to run outside it
- `edge get <path>`: one read-only GET against the running Studio or Spark service (`--base-url`, default `http://127.0.0.1:8765`), for example `/api/service`
- `jobs show|wait|cancel <job_id>`: inspect, follow, or cancel a job on the Spark service or Mac Studio (`--port`)
- `model fetch [--download]`, `engine install`: inspect/complete pinned checkpoints on either home; build the locked Spark speech engine offline
- `delete`: remove a saved voice; use `--dry-run` before destructive deletion

A DGX Spark has no speakers or microphone: `say`, `render --play`, `record` and `record plan` refuse there (`device_unavailable`). Render instead, and capture through the Studio's **Record live** or a file imported with `clone review --audio`.

`doctor` identifies the active home (`mac` or `spark`) and its pinned model
revisions (`model_revisions` on Mac; `models.checkpoints` on DGX Spark). Spark
results carry actual worker-source and CUDA provenance; a completed result does
not establish audible quality.

## Direct delivery contract

To preserve an existing performance, use its [clip or saved WAV](state-and-recovery.md#runtime-state-contract).
For a new reading:

- start with `doctor` to verify local readiness without loading models
- inspect the existing library with `list`, read a candidate's reference line with `show`, and choose a suitable saved voice with `resolve`
- on a Mac, use `say "<text>" --voice <voice_id>` for ephemeral local playback or fast audition; without `--voice` it speaks the most recently created voice
- if the library is empty or no voice is suitable, explain that creation is needed or offer the closest available voice; a speech-only request does not itself cover saving a new library voice
- use `render` for a new WAV with provenance; on a DGX Spark listen in the browser or download the WAV

For voice-creation tasks, including requests for a new persona or recurring narrator, choose the path as [Workflow recipes](workflow-recipes.md#choose-an-existing-voice-design-clone-or-record) describes:

- `design` saves one recording of its reference line as the voice, as [Voice design](voice-design-best-practices.md) explains
- `clone review` then `clone save` import existing audio
- `record` captures the reference clip directly; it is an ingress into clone save, not a separate persisted voice type
- on a Mac, use `record plan` before interactive capture when an agent harness is driving the flow; on DGX Spark, capture happens in the Studio's **Record live**

## Current language contract

Product-supported languages:

- `Chinese`
- `English`
- `French`
- `German`
- `Italian`
- `Japanese`
- `Korean`
- `Portuguese`
- `Russian`
- `Spanish`

`Auto` exists upstream but is not a supported product input in this repo.

## Local runtime boundary

On a Mac, the in-process MLX adapter exposes two generation paths:

- Voice design through `generate_voice_design(text, instruct, language)`
- Reuse through Base-model `generate(text, ref_audio, ref_text, lang_code)`

On DGX Spark, the service's isolated CUDA worker runs the upstream Qwen
checkpoints through `faster-qwen3-tts` or `qwen-tts-hf`: voice design, and
clone in context from the saved reference and its text. Neither home exposes
the full upstream `qwen_tts` helper surface directly.

This home's ASR assists record/clone review and public audio-only `transcribe`;
no private runtime is needed. Mac uses its serialized MLX runtime; DGX Spark
uses its isolated CUDA worker inside `voices.service`.

## Persisted voice layout

Each saved voice lives under:

```text
~/.voices/<voice_id>/
  reference.wav
  reference.txt
  voice.json
```

Runtime reads and writes schema v2 only.

Rendered outputs live under the home's output root: `./outputs` of the working
directory on a Mac (or `--out-dir`), the service's
`~/.local/share/voices/outputs` on DGX Spark.

```text
<output root>/<voice_id>/
  <timestamp>__<text-slug>.wav
  <timestamp>__<text-slug>.json
```

Output sidecars remain schema v2. New renders add `base_model_revision` and `runtime`; old sidecars without these fields remain unchanged and read as unknown/null. Runtime source SHA-256 covers installed Python bytes at observation, not a Git commit or previously imported bytecode; package versions cover the declared selected-dependency scope. Do not manufacture historical provenance or promise byte-identical regeneration. Use `outputs list` and `outputs show`, not filenames or Rich tables.

## Prompt-pack contract

`design-batch` accepts:

- `.jsonl` rows with `id`, `instruct`, and optional `name`, `language`, `text`; any other field is rejected
- `.txt` prompt lines, with one shared reference line supplied through `--text`

If a `.jsonl` row omits `text` or sets it to null, the operator must still provide a shared reference line through `--text` before the pack is runnable; every row that uses it gets the same way of speaking. A blank `text` fails the whole pack, even with `--text`.

The repository's `examples/prompts` holds optional samples, not an installed prerequisite, canonical policy or a style to copy. Write rows as [Several voices](voice-design-best-practices.md#several-voices) describes.

## UI contract

The bundled UI supports:

- browse and filter
- preview playback of saved references
- same-line compare across multiple saved voices
- exact-preview export or a new render, both with WAV and provenance sidecar
- a creation hub with `Design`, `Clone file`, and `Record live`
- explicit review-time playback for imported and recorded take review before save
- transcript review before saving imported or recorded clone voices
- immediate detail clearing when the selected voice changes so stale metadata is not shown for a new target

The UI is a supporting local edge. The CLI remains canonical.

The UI lifecycle contract is:

- on Mac, `voices ui` launches one local FastAPI/browser process for the selected library and port (`--port`, `--public-origin https://<host>`); cleanup uses its owning terminal (there is no `voices ui status` or `voices ui stop`)
- on DGX Spark, `voices.service` (`voices service install|start|stop|status|settle|uninstall`) serves the Studio on `127.0.0.1:8765`, admitting one optional `--public-origin https://<host>` configured at `service install`
- both homes listen only on `127.0.0.1` (also addressed as `localhost`, not `[::1]`); there is no `--host`
