---
name: voices-local-studio
description: "Operate local Voices on Apple Silicon Mac or DGX Spark: create/select/review voices, generate speech, transcribe an existing WAV, or align supplied text to audio. Not generic TTS/provider advice or skill-package authoring."
---
# Voices Local Studio

## Existing performance, new reading or new voice?

- **“Keep that one.”** Save the exact take the person heard. The same voice,
  text and settings can produce a different performance. Never substitute
  a new render.
- **“Same voice, next paragraph.”** Use the chosen saved voice for a new
  reading. Speaking doesn't authorize design, recording or saving a clone.
- **“Make a voice for this series.”** Create a reusable reference. Designing,
  importing a clone and recording a speaker are different requests.

Ask whether “again” means replay or reread only if context leaves it open.
[Transcription and timing](#transcription-and-timing) use an existing WAV,
not a new reading or a library voice. This skill covers operation, not
general TTS advice, development or release checks.

## Find the right home

First check the executable (`command -v voices`) and `home` (`voices --json doctor`).
Each home has its own library, jobs and outputs. Report a missing or mismatched
installation; don't provision a checkout, environment, cache or fallback.
See [Voices setup](https://github.com/Tiziano-AI/voices).

- **Apple Silicon Mac:** MLX uses the shared Hugging Face cache. `voices ui`
  launches Studio on `127.0.0.1`. Its terminal owns and stops it. Inspect
  processes only for necessary cleanup. To switch libraries, use
  `--library <dir>` after the subcommand or set `VOICES_LIBRARY`.
  Outputs default to `./outputs` unless you set `--out-dir`.
- **DGX Spark:** `voices.service` runs Studio and CLI jobs with `gpu-slot`,
  the locked CUDA engine and offline hub. It owns the library and
  `~/.local/share/voices/outputs`. Leave `--library`, `VOICES_LIBRARY` and
  `--out-dir` unset.

## Keep or replay a take

A voice ID identifies the speaker, not the take. Look on the original
home even if the voice has left the library.

- **Saved:** in the original output root, find candidates with
  `voices --json outputs list --voice <voice_id>` and verify the chosen WAV
  and JSON sidecar with `voices --json outputs show <voice_id> <filename>`.
  Reuse the pair and return both paths. Never backfill provenance with today's settings.
- **In the original Studio session:** **Replay preview** or a card's **Play**
  replays the take. **Play preview** generates another. Use **Save preview**
  or the chosen card's **Save clip**. After edits, **Save original clip**
  keeps the earlier audio and inputs. **Save compared clips** saves the set,
  not just the winner. Verify each requested WAV and JSON link.
- **Interrupted save or missing take:** check for a completed export first.
  Saving a retained take again returns the original result; verify both files
  still exist. If the original is gone, say so. If unsure which take, ask
  rather than guessing by text or recency.
  See [partial saves and expired takes](references/state-and-recovery.md).

## Read with a saved voice

Find candidates with `voices --json list` (`--language`, `--source design|clone`,
`--query`, `--limit`) or `voices --json resolve <query>`. Check the reference
line with `voices --json show <voice_id>`. Give the exact ID: without
`--voice`, `say` uses the newest voice. Omit `--language` for the saved
language. If none fits, offer the closest match or ask about creation.
An empty library isn't permission to create a voice.

- **Mac playback only:** `voices say "<text>" --voice <voice_id>` leaves
  no take to save later.
- **Keep a new reading:** `voices --json render <voice_id> --text-file <path>`
  or Studio **Render export** generates a new performance. Verify the WAV
  and sidecar. To hear and keep the same take on Mac, add `--play` to
  [one render](references/operator-recipes.md#direct-local-playback).
- **Listen on Spark:** use the Studio in the browser, or download a rendered
  WAV from the Studio's address at `/api/outputs/<voice_id>/<wav name>`.
  The Spark has no speakers: `say` and `render --play` refuse.

## Create a reusable voice

Choose the requested method. Use `--dry-run` where available before writing.

- **[Design](references/voice-design-best-practices.md):** `design` generates
  and saves a reference. Describe in English who speaks, to whom and in what
  situation. For `--text`, use a typical line of the real text in the spoken
  language: later speech continues from that recording. Test range in audition.
- **Import:** use only [audio the operator may clone](references/voice-clone-best-practices.md).
  [Review](references/record-and-clone-workflow.md) with `voices --json clone review`.
  Run `voices --json clone save` only after the operator accepts the audio
  and transcript.
- **Record:** on Mac, ask for the language and run `voices --json record plan`.
  Show the exact guided script and duration or the free-mode stop rule.
  Confirm readiness before capture and [review the take](references/interactive-review-and-playback.md)
  before saving. Spark refuses `record` and `record plan`; use the browser's
  **Record live** or **Clone file**. For audio already on Spark,
  `clone review --audio` imports the file but the Spark can't play it.

Verify the saved voice. Reserve deletion for an explicit request and
check `--dry-run` first.

## Transcription and timing

Use [Operator recipes](references/operator-recipes.md) for requested inference:

- **What was said?** `voices --json transcribe --audio <wav> --language English --model-revision <40-hex-sha>`
  recognizes audio alone. Use the actual public language name and this
  home's ASR revision from `doctor`. It saves no voice or review.
- **When are these words spoken?** `voices --json align` estimates times
  for supplied words. It cannot verify that they were spoken.

Neither assesses how the take sounds.

## Service and installation boundaries

The plugin supplies guidance, not a runtime, endpoint, credentials or
permission to administer a host. Installation downloads no model weights.
Models have separate licenses and use disk and unified memory. Disabling or
removing the plugin leaves the CLI, models, library, outputs, saved reviews
and any running Studio intact.

On Spark, inspect `voices --json service status`. Follow jobs with
`voices jobs show|wait <id>`; cancel with `voices jobs cancel <id>` only
when authorized. On `service_not_running`, check the message and the
[job or saved result](references/operator-recipes.md#dgx-spark-native-service).
Don't resubmit work that may have been accepted. For authorized service work use
`voices service install|start|stop|settle|uninstall`. Recover a kept grant
with `settle` or `start`, never by deleting state files. `voices release`
frees an idle GPU. Never stop another workload or install Mac MLX on Spark.

Use `voices model fetch` to inspect checkpoints. Only with installation
intent, `voices model fetch --download` completes them and
`voices engine install --wheelhouse <dir> --python <cpython-3.14.9>` builds
the Spark engine. Missing checkpoints or engine can prevent service startup.

## Further reading

- [Local Product Contract](references/local-product-contract.md)
- [Workflow Recipes](references/workflow-recipes.md)
- [STT Capability And Language Contract](references/stt-capability-and-language-contract.md)
- [Troubleshooting And Evaluation](references/troubleshooting-and-evaluation.md)
- [Upstream Capability Matrix](references/upstream-capability-matrix.md)
- [Review Scenarios](references/review-scenarios.md)
