---
name: voices-local-studio
description: "Operate local Voices on Apple Silicon Mac or DGX Spark: create/select/review voices, generate speech, transcribe an existing WAV, or align supplied text to audio. Not generic TTS/provider advice or skill-package authoring."
---
# Voices Local Studio

## Setup and lifecycle

This skill operates an independently installed `voices` CLI on either native
home: an Apple Silicon Mac (MLX + `voices ui`) or a DGX Spark (`voices.service`
over `gpu-slot` with its locked CUDA engine). This skill includes no account, endpoint or model weights. Local model snapshots use disk
and unified memory and retain their own licenses; installation
of this guidance downloads none. Use the repository's CLI setup instructions
when the command is missing, rather than bootstrapping a runtime from this skill.
Disabling or uninstalling the plugin leaves the CLI, model cache, library,
outputs and saved reviews intact and does not stop an already-running studio.

## Use when

- the user wants to operate the local voices product or CLI on an Apple Silicon Mac or DGX Spark
- the task is voice selection, voice design, imported clone review/save, record-to-clone, transcript review, creation-hub operation, playback review, spoken-output generation, audio-only transcription, or supplied-text alignment for that product
- the work needs local product state rather than generic upstream voice advice

## Do not use when

- the task is generic audio or speech guidance with no local product in scope
- the task is hosted/provider comparison, upstream Qwen advice, or generic TTS strategy without operating this local product
- the work is generic skill/package authoring, package maintenance, release proof, or repo development workflow; use the repo docs and package-quality skills instead
- the task belongs to a different local product

## Workflow

1. Resolve the installed CLI with `command -v voices`. Inspect its doctor identity and executable, not a presumed home-directory path or another project's Python environment.
2. Use the single installed CLI and, on Mac, the standard shared Hugging Face cache (on DGX Spark, DGX's offline hub and the locked Spark engine). Do not provision a private checkout, Python/venv, duplicate model cache, or fallback; report an unavailable or mismatched installation concretely. Never stop another Spark workload or install Mac MLX packages on Spark.
3. Use the bundled references below to explain the contract, not to substitute source inspection for the actual selected runtime. Missing installation or release repair belongs to the [Voices repository](https://github.com/Tiziano-AI/voices), not a guessed local checkout.
4. Start product operation with `voices --json doctor`; `--library <dir>` (or `VOICES_LIBRARY`) selects a non-default library on Mac and goes after the subcommand; on DGX Spark the service's library is the only one, so leave both unset (commands that read or change voices refuse another with `invalid_input`). `doctor` reports `home` (`mac` or `spark`) and that home's pinned models and revisions. For saved-voice work, inspect with `voices --json list`, narrowed by `--language <language>`, `--source design|clone`, `--query <text>` or `--limit <n>`; turn a name or search text into one id with `voices --json resolve <query>`; and read one voice's full record, including the reference line it speaks from, with `voices --json show <voice_id>`. Transcription and alignment need no library selection.
5. For direct say, read, narrate, or render requests, choose an existing voice from `list`, `resolve` and `show`, then use `voices say "<text>" --voice <voice_id>` for local playback on a Mac, or `voices --json render <voice_id> --text-file <path>` for saved output on either home. The render's JSON names its WAV and sidecar: under `./outputs` of the working directory on a Mac (unless `--out-dir`), under the service's `~/.local/share/voices/outputs` on DGX Spark. A DGX Spark has no speakers, so `say` and `render --play` refuse (`device_unavailable`): render, then the operator downloads the WAV from the Studio's address at `/api/outputs/<voice_id>/<wav name>`, or speaks the line in the Studio ([DGX Spark native service](references/operator-recipes.md#dgx-spark-native-service)). Name the voice: without `--voice`, `say` speaks the most recently created voice in the library, whichever that is. Leave `--language` unset so the voice speaks its saved language ([Direct local playback](references/operator-recipes.md#direct-local-playback)).
6. On a Mac, launch the bundled UI with `voices ui` (it listens only on `127.0.0.1`); the terminal that launched it owns and stops it, and ordinary process inspection is only for necessary cleanup. On a DGX Spark, `voices.service` serves the Studio and CLI jobs: inspect it with `voices --json service status`, manage it with `voices service install|start|stop|settle|uninstall`, free an idle GPU with `voices release`, and follow jobs with `voices jobs show|wait|cancel <id>`. `service_not_running` means the service did not answer, and its message says what to check before anything is sent again ([DGX Spark native service](references/operator-recipes.md#dgx-spark-native-service)); when it names nothing, `voices service start` starts the service. Use `voices model fetch [--download]` to inspect or complete pinned checkpoints on either home. When doctor's Spark `refusals` name a missing speech engine or checkpoint, the service cannot start until `voices engine install --wheelhouse <dir> --python <cpython-3.14.9>` and `voices model fetch --download` supply them; both are installation steps that need the operator's intent.
7. `design` generates and saves a reusable library voice. A request to create a new voice, persona, or recurring narrator can cover that directly; an ordinary say/read/render request or a poor library match does not. If creation is needed but not covered, surface the choice between an available voice and creating a new one. Before designing, start from who speaks, to whom, where it will be heard and in which language, and take a typical line of the real text as `--text`, because that reference line is saved with the voice and every later line continues from it ([Voice Design](references/voice-design-best-practices.md)). Reserve `clone review`, `clone save`, `record`, and `delete` for their corresponding user intent; use `--dry-run` when available before writes or deletion.
8. For imported clone work, use `voices --json clone review` to create the review handoff, then `voices --json clone save` only after the operator accepts the audio/transcript.
9. On a Mac, in agent-harness record flows, run `voices --json record plan` first; ask language first; show the exact guided script plus duration for guided mode, or the exact stop rule for free mode, before capture starts. A DGX Spark has no microphone: `record` and `record plan` refuse (`device_unavailable`), so the operator records in the Studio's **Record live** in their browser, uploads a recording in its **Clone file**, or you import a file already on the Spark with `clone review --audio`.
10. For supplied-text timing, use `voices --json align` as described in [Operator Recipes](references/operator-recipes.md). This runs a model without capture/playback; require operator intent and never call alignment speech verification.
11. For recognition from an existing WAV, use `voices --json transcribe --audio <wav> --language English --model-revision <40-hex-sha>` with explicit inference intent, taking this home's ASR revision from `doctor` (a DGX Spark accepts only its pin). It accepts public language names such as `English` or `Italian`, not a supplied transcript, and returns recognition plus audio/model/runtime identity without creating a voice or review candidate. ASR evidence does not replace listening-quality acceptance; see [Operator Recipes](references/operator-recipes.md).
12. Studio **Save preview**, **Save clip**, **Save original clip** and **Save compared clips** retain exact preview bytes and their generation-time provenance. Noncurrent clips retain their original inputs; explicitly save the original rather than presenting it as current. CLI `render` or studio **Render export** without a preview generates a new performance. A take the studio no longer keeps fails rather than substituting new audio; repeated save reuses the same pair. See [State and recovery](references/state-and-recovery.md) for failed takes and partial exports.
13. Verify the resulting output, saved voice, sidecar or blocking state against the selected runtime. Do not backfill older unknown provenance or treat upstream guidance as the local contract. On DGX Spark, if `voices.service` stops with a kept GPU grant, settle it through `voices service settle` or `voices service start` ([State and recovery](references/state-and-recovery.md#studio-and-spark-service-lifecycle)) rather than deleting state files.

## References

- [Local Product Contract](references/local-product-contract.md)
- [Operator Recipes](references/operator-recipes.md)
- [Workflow Recipes](references/workflow-recipes.md)
- [Interactive Review And Playback](references/interactive-review-and-playback.md)
- [Record And Clone Workflow](references/record-and-clone-workflow.md)
- [STT Capability And Language Contract](references/stt-capability-and-language-contract.md)
- [State And Recovery](references/state-and-recovery.md)
- [Troubleshooting And Evaluation](references/troubleshooting-and-evaluation.md)
- [Upstream Capability Matrix](references/upstream-capability-matrix.md)
- [Voice Design](references/voice-design-best-practices.md)
- [Voice Clone Best Practices](references/voice-clone-best-practices.md)
- [Review Scenarios](references/review-scenarios.md)
