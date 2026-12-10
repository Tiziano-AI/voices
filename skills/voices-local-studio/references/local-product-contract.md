# Local product contract

Current operating authority:

- installed CLI: resolve `command -v voices`; do not assume an installation directory
- runtime evidence: `voices --json doctor`, including executable, source identity, selected dependency versions, cache and default model revisions
- explanatory source contracts: `README.md` and `ARCH.md` in the [Voices repository](https://github.com/Tiziano-AI/voices); the bundled references cover operating the installed product without a checkout
- external consumers use this one installed CLI and, for MLX, the standard shared Hugging Face cache, never their own Voices source/Python/venv, duplicate cache or provisioner; explicit DGX uses its retained offline foundation

Repository development commands are not an operating fallback. Report missing or mismatched installation; do not create a private replacement.

## Product shape

`voices` is a local-first voice studio with two native homes: Apple Silicon Mac
(Qwen3-TTS through MLX, loopback `voices ui`) and DGX Spark (loopback
`voices.service` with an isolated CUDA worker over `gpu-slot`). On Mac,
explicitly selected optional DGX compute remains available until Spark replaces it.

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
- `record plan`: inspect recording script, timing, and stop rule without using the microphone
- `record`: capture microphone audio and finish as a saved clone voice
- `say`: ephemeral playback through macOS speakers
- `render`: write a WAV plus JSON sidecar; `--model-revision` accepts a full 40-hex Base SHA
- `align`: estimate supplied-text word times from existing audio, with model revision/runtime and explicit non-verification semantics
- `transcribe`: recognize an existing WAV with required public language and immutable ASR revision; return transcript and audio/model/runtime identity without capture, playback or library writes
- `ui`: serve the bundled local browser UI on Mac (refuses on DGX Spark, naming `voices service start`)
- `service install|start|stop|status|settle|uninstall`, `release`: manage `voices.service` and release an idle GPU on DGX Spark (refuse on Mac)
- `jobs show|wait|cancel <job_id>`: inspect, follow, or cancel a job on the Spark service or Mac Studio (`--port`)
- `model fetch [--download]`, `engine install`: inspect/complete pinned checkpoints on either home; build the locked Spark speech engine offline
- `compute inspect`, `compute collect`: inspect or collect one retained legacy remote DGX invocation without resubmitting, saving a voice or publishing output
- `delete`: remove a saved voice; use `--dry-run` before destructive deletion

Global `--compute dgx --dgx-host <existing-alias>` and optional
`--dgx-ssh-config <existing-config>` precede the subcommand and select one CLI
invocation or studio session. VoiceDesign, Base TTS, audio-only ASR and alignment
share that selection, with no automatic fallback. Reference review, library,
capture, normalization, playback and exact-preview export stay on Mac. Existing
SSH authorization/strict known hosts, retained offline CUDA image, two audio
overlays, pinned checkpoints and an operator-admitted vacant lane are required;
Voices provisions none of them or stops other workloads. Never install the Mac
MLX wheel on DGX. See [Operator Recipes](operator-recipes.md#optional-dgx-compute)
and [State and recovery](state-and-recovery.md#interrupted-dgx-work).

Doctor's `compute.models` identifies the selected backend's model/revision
catalogue. Its local `runtime` is not remote readiness or CUDA identity. Remote
results carry actual checkpoint, worker-source, controls and CUDA/image
provenance; a completed result does not establish audible quality.

## Direct delivery contract

For direct spoken-output tasks:

- start with `doctor` to verify local readiness without loading models
- inspect the existing library with `list`, read a candidate's reference line with `show`, and choose a suitable saved voice with `resolve`
- use `say "<text>" --voice <voice_id>` for ephemeral local playback or fast audition; without `--voice` it speaks the most recently created voice
- if the library is empty or no voice is suitable, explain that creation is needed or offer the closest available voice; a speech-only request does not itself cover saving a new library voice
- use `render` for persisted output with provenance or when you need a file artifact to hand back

For voice-creation tasks, including requests for a new persona or recurring narrator, choose the path as [Workflow recipes](workflow-recipes.md#choose-an-existing-voice-design-clone-or-record) describes:

- `design` saves one recording of its reference line as the voice, as [Voice design](voice-design-best-practices.md) explains
- `clone review` then `clone save` import existing audio
- `record` captures the reference clip directly; it is an ingress into clone save, not a separate persisted voice type
- use `record plan` before interactive capture when an agent harness is driving the flow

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

The local adapter currently exposes two relevant generation paths:

- Voice design through `generate_voice_design(text, instruct, language)`
- Reuse through Base-model `generate(text, ref_audio, ref_text, lang_code)`

The local product does not expose the full upstream `qwen_tts` helper surface directly.

The selected backend's ASR assists record/clone review and public audio-only
`transcribe`; no private runtime is needed. MLX uses its shared serialized
runtime; explicit DGX uses its retained audio overlay.

## Persisted voice layout

Each saved voice lives under:

```text
~/.voices/<voice_id>/
  reference.wav
  reference.txt
  voice.json
```

Runtime reads and writes schema v2 only.

Rendered outputs live under:

```text
./outputs/<voice_id>/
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

- `voices ui` launches one local FastAPI/browser process for the selected library and port
- the studio displays its effective compute backend; selecting DGX does not expose a remote speech listener
- it listens only on `127.0.0.1` (also addressed as `localhost`, not `[::1]`); there is no `--host`
- `--port` selects the listening port for that process
- `--public-origin https://<host>` admits one HTTPS hostname whose proxy forwards to that listener; use it only when the operator names that hostname
- cleanup uses the terminal process that launched `voices ui`; there are no `voices ui status` or `voices ui stop` subcommands
