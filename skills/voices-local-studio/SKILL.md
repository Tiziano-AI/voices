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
[Transcription and timing](#transcription-and-timing) use existing audio,
not a new reading or a library voice. This skill covers operation, not
general TTS advice, development or release checks.

## Find the right home

**Before running commands or sharing results**, confirm that the host, account,
model, other readers and destinations may see the input and command output,
including paths, library metadata, transcripts, job or output lists and
audio. Narrow the read or stop if not.

Check `command -v voices` and `home` in `voices --json doctor`. Each home has its own
library, jobs and outputs. [Check a running Studio separately](references/state-and-recovery.md#studio-and-spark-service-lifecycle).
Report missing or mismatched installations;
don't provision a checkout, environment, cache or fallback.
[Setup](https://github.com/Tiziano-AI/voices).

- **Apple Silicon Mac:** MLX uses the shared Hugging Face cache and may
  download missing pins on first use. Check download authority first.
  `voices ui` launches Studio on `127.0.0.1`. To switch libraries, use
  `--library <dir>` after the subcommand or set `VOICES_LIBRARY`.
  Studio uses `./outputs`; CLI output commands accept `--out-dir`.
- **DGX Spark:** `voices.service` runs Studio and CLI jobs with `gpu-slot`,
  the locked CUDA engine and offline hub. It owns the library and
  `~/.local/share/voices/outputs`. Match its library and omit `--out-dir`.
  Check `voices --json service status`; use the ready service.

## Keep or replay a take

A voice ID identifies the speaker, not the take. Look on the original
home even if the voice has left the library.

- **Saved:** in the original output root, find candidates with
  `voices --json outputs list --voice <voice_id>`.
  `voices --json outputs show <voice_id> <filename>` checks the JSON sidecar
  and WAV path, not the audio bytes.
  Reuse the pair and return both paths. Never backfill provenance with today's settings.
- **In the original Studio page:** takes can expire or be evicted early. **Replay preview**
  or a card's **Play** replays the take. **Play preview** generates another. Use **Save preview**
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

- **Mac playback only:** `voices say "<text>" --voice <voice_id>` plays
  a temporary WAV, not a take you can save later.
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
  Run `voices --json clone save` only after the operator approves the named
  review WAV and transcript. Browser **Clone file** is a separate review.
- **Record:** confirm permission to clone the speaker. On Mac choose the
  language with the operator and run `voices --json record plan`.
  Show the exact guided script and duration or explain free mode: Enter ends one
  take; Ctrl-C aborts. Warn that invalid input (including a free take under
  3 s) can restart the mic without asking in either mode. Don't run `record`
  with one-take permission. Confirm readiness before capture and
  [review the take](references/interactive-review-and-playback.md)
  before saving. Spark refuses `record` and `record plan`; use the browser's
  **Record live** or **Clone file**. For audio already on Spark,
  `clone review --audio` imports the file but the Spark can't play it.

Verify the saved voice. Reserve deletion for an explicit request and
check `--dry-run` first.

## Transcription and timing

Use [Operator recipes](references/operator-recipes.md) for requested inference:

- **What was said?** `voices --json transcribe --audio <wav> --language English --model-revision <40-hex-sha>`
  recognizes audio alone. Use the actual public language name and this
  home's ASR revision from `doctor`. It saves no voice or review; Spark
  keeps job data and results.
- **When are these words spoken?** `voices --json align` estimates times
  for supplied words. It cannot verify that they were spoken.

Neither assesses how the take sounds.

## Service and installation boundaries

The plugin supplies guidance, not a runtime or permission to manage a host.
Removing it leaves Studio, CLI, models and assets intact. Models have separate
licenses and need disk and memory.

A lost reply can hide a finished job. **Don't resubmit**: a new Spark job
command uses a new key. [Recover by identity](references/operator-recipes.md#lost-replies);
`jobs wait` exit 0 doesn't prove stage success. Cancel only when authorized.
Stopping Spark doesn't drain work; `voices release` only requests idle GPU return.
Never delete custody records, stop another workload or install MLX on Spark.

## Further reading

- [Local Product Contract](references/local-product-contract.md)
- [Workflow Recipes](references/workflow-recipes.md)
- [STT Capability And Language Contract](references/stt-capability-and-language-contract.md)
- [Troubleshooting And Evaluation](references/troubleshooting-and-evaluation.md)
- [Upstream Capability Matrix](references/upstream-capability-matrix.md)
- [Review Scenarios](references/review-scenarios.md)
