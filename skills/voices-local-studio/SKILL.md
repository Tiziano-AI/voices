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

If “again” could mean replay or reread and the context doesn't settle it,
ask which. For an existing WAV, [transcription and timing](#transcription-and-timing)
need neither a new reading nor a library voice. Use this skill to operate
Voices, not for general TTS advice, development or release checks.

## Find the right home

Resolve `command -v voices` and run `voices --json doctor` before operating
the product. Check the executable and `home`: Apple Silicon Mac (MLX) and
DGX Spark (locked CUDA engine) have independent libraries, jobs and outputs.
Use the Mac's standard shared Hugging Face cache or the Spark's offline hub.
Report a missing or mismatched installation; don't provision a checkout,
environment, cache or fallback. See the [Voices setup instructions](https://github.com/Tiziano-AI/voices).

- **Mac:** `voices ui` launches the Studio on `127.0.0.1`. Its terminal
  owns and stops it. Inspect processes only for necessary cleanup.
  A non-default `--library <dir>` goes after the subcommand; `VOICES_LIBRARY`
  also selects a library. Outputs default to `./outputs` in the working
  directory unless you set `--out-dir`.
- **DGX Spark:** `voices.service` serves the Studio and CLI jobs over
  `gpu-slot`. Leave `--library`, `VOICES_LIBRARY` and `--out-dir` unset.
  The service owns the library and `~/.local/share/voices/outputs`.

## Keep or replay a take

Identify the clip in the original Studio session or the saved output on
that home. A voice ID identifies the speaker, not the take. Don't require
the voice to still be in the library.

- **Already saved:** reuse the WAV and its JSON sidecar. Find candidates with
  `voices --json outputs list --voice <voice_id>` and check the chosen pair
  with `voices --json outputs show <voice_id> <filename>` in the original
  output root. Return the paths, not a recipe to regenerate the audio.
  Never fill gaps in historical provenance with today's settings.
- **Still in Studio:** use **Replay preview** or the card's **Play** to hear
  it again. **Play preview** generates another take. To keep a take, use
  **Save preview** or the chosen board card's **Save clip**. After edits,
  **Save original clip** preserves the earlier audio and its original inputs.
  Use **Save compared clips** only to keep the set, not a single winner.
  Verify the WAV and JSON links for each requested take.
- **Save interrupted or take missing:** check for a completed export first.
  Repeating a save for a retained take returns the original result. Verify both
  files still exist. If the original is gone, say so. If you can't tell which
  take was meant, ask rather than guessing from the text or the newest file.
  [State and recovery](references/state-and-recovery.md) covers partial saves
  and expired takes.

## Read with a saved voice

Use `voices --json list` (filters: `--language`, `--source design|clone`,
`--query`, `--limit`), `voices --json resolve <query>` for a name or search,
and `voices --json show <voice_id>` to check the reference line. Give the
exact ID: without `--voice`, `say` uses the newest voice. Leave `--language`
unset to speak in the voice's saved language. If none fits, offer the closest
match or ask about creating a voice. An empty library isn't permission to
create one.

- **Hear it now on Mac:** `voices say "<text>" --voice <voice_id>` is
  temporary. It leaves no take to save later.
- **Keep a new reading:** `voices --json render <voice_id> --text-file <path>`
  or Studio **Render export** generates a new performance. Verify the WAV
  and sidecar. To hear and keep the same take on Mac, add `--play` to
  [one render](references/operator-recipes.md#direct-local-playback).
- **Listen on Spark:** use the Studio in the browser, or download a rendered
  WAV from the Studio's address at `/api/outputs/<voice_id>/<wav name>`.
  The Spark has no speakers: `say` and `render --play` refuse.

## Create a reusable voice

Choose the requested method. Use `--dry-run` where available before writing.

- **Design:** `design` generates and saves a reference. Describe in English
  who speaks, to whom and in what situation. Use a typical line of the real text
  in the spoken language for `--text`: later speech continues from that
  recording. Test the range in audition. See [Voice design](references/voice-design-best-practices.md).
- **Import:** use only [audio the operator may clone](references/voice-clone-best-practices.md).
  Use `voices --json clone review` for the
  [review handoff](references/record-and-clone-workflow.md). Run
  `voices --json clone save` only after the operator accepts the audio and
  transcript.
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
