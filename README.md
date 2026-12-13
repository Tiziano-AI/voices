<img src="skills/voices-local-studio/assets/voices.png" width="72" height="72" alt="">

# Voices

Create reusable voices, try real lines, and keep the performance you like.
Run on Apple Silicon Mac (MLX) or DGX Spark (isolated CUDA worker over
`gpu-slot`). Each host runs inference and keeps its library, jobs and outputs.
Studio plays and records on the browser device; uploads go to the host.

Design a synthetic voice or import a recording you have permission to use.
Saved voices are reference audio and transcripts, not trained models. Speech
exports are WAV files with JSON provenance; the studio can save the exact
preview you heard rather than generating it again.

[Setup](#setup) · [First saved result](#first-saved-result) ·
[Commands](#command-reference) · [Agent plugin](PLUGIN.md) ·
[Development](devtools/README.md)

## Release 0.5.3

The [operator skill](skills/voices-local-studio/SKILL.md) explains how to use an existing Studio,
approve the exact recording before saving a clone, and [recover a lost
reply](docs/spark-cli.md#waiting-for-a-job) without submitting twice.
A timeout can still omit the job key. On Spark, [coordinate a quiet
stop](docs/spark-service.md#host-maintenance) before upgrading the CLI
and service together. No speech engine, model or data changes.

## Release 0.5.2

The [agent skill](skills/voices-local-studio/SKILL.md) distinguishes keeping
a take from reading the text again or creating a voice. “Keep that one”
means save the exact performance you heard. Rendering again makes a new
take. No changes to Studio controls or speech generation.

## Requirements

- Apple Silicon Mac (in-process MLX) or DGX Spark Linux aarch64 ([native service](docs/spark-service.md))
- Python `>=3.15.2,<3.16` ([security fixes](https://www.python.org/downloads/release/python-3152/)); `.python-version` selects `3.15.2` (Spark's isolated speech engine uses CPython `3.14.9`)
- [uv](https://docs.astral.sh/uv/getting-started/installation/)
- [pnpm](https://pnpm.io/installation) and Node.js for source builds; `web/package.json` selects their versions
- FFmpeg on `PATH` for audio import/review, recording, `transcribe` and `align`

Model snapshots need disk space and free unified memory; no minimum-memory
configuration has been qualified. Inference stays local, with no cloud fallback.
Models use pinned revisions under their own licenses. A Mac may download missing
models into the shared Hugging Face cache on first use. Spark reads DGX's hub
offline; fetching requires `voices model fetch --download`.

## Setup

Already installed? Go to [first use](#first-saved-result). Agents and Spark
use the [installed CLI](devtools/README.md#repository-and-global-command).
For a new Spark, see [provisioning](docs/spark-service.md#first-install).
For development in a Mac checkout only:

```bash
git clone https://github.com/Tiziano-AI/voices.git
cd voices
pnpm --dir web install --frozen-lockfile
pnpm --dir web build
uv sync --locked
```

Use `--dir web` to select the project's toolchain and build **before** Python
sync: Hatch includes the UI. Both locks apply without replacing ambient tools.
A prebuilt wheel needs neither Node nor pnpm.

## First saved result

With the installed CLI, use `voices` instead of `uv run voices` throughout.
Check the intended host, library and output paths before creating anything.

**Mac.** Use the open Studio for that library and output folder, or check
`uv run voices --json doctor` and start `uv run voices ui` there.

**Spark.** Check the installed command and service on the chosen host:

```bash
command -v voices
voices --json doctor
voices --json service status
```

With `home: "spark"`, no `refusals` and the [intended service](docs/spark-service.md#status)
`serving`, open Studio at its authorized address (on-host: `http://127.0.0.1:8765`).
Refer problems to the host operator. Don't reinstall, download or restart to open Studio.

**In either Studio:**

1. In **Design**, name the voice, choose its language and describe the
   speaker in English. Give a typical line in the spoken language.
   **Create voice** saves the reference before you hear it.
2. Enter a real line and choose **Play preview**.
3. Like that take? **Save preview** while it's still available. Check
   **Download WAV** and **Download JSON** for the clip and its provenance.
   Downloads are copies; the pair stays on the serving host.

Alternatively, in the Mac checkout, check the plan (no audio), then create
a voice and render a new performance:

```bash
voice=(--id bike_mechanic --name "Bike Mechanic" --language English
  --instruct "A bike mechanic in his thirties talking a beginner through a repair. Mid-low, easy and practical; he says each step, then waits."
  --text "Spin the back wheel. If it rubs once each turn, the rim is bent, not the brake.")
uv run voices --json design "${voice[@]}" --dry-run
```

If `save` is `create` and the plan matches your intent, in the same shell:

```bash
uv run voices design "${voice[@]}" &&
  uv run voices --json render bike_mechanic "Loosen the bolt half a turn, then try again." &&
  uv run voices --json outputs list --voice bike_mechanic
```

Installation starts no inference or capture. Removing the CLI or plugin
preserves the library, renders, reviews and model cache.

## Agent plugin

The [Voices plugin](PLUGIN.md) gives Codex or Claude Code the
`voices-local-studio` skill. Installing or updating it does not install or
update the CLI, Studio, engine or models.

## Command reference

### `ui`

Launch the bundled local browser studio.

```bash
uv run voices ui
uv run voices ui --library ~/.voices --port 9901 --no-open
```

Stop your Mac Studio with Ctrl-C in its terminal. A missing bundle needs
a rebuild or wheel reinstall. `--public-origin https://HOST` adds an allowed
[origin](ARCH.md#local-http-contracts), not publication or authentication.
Spark refuses `ui`; its [service](docs/spark-service.md) serves Studio.

### JSON mode

Add global `--json` before the command when Codex or another tool needs stable output:

```bash
uv run voices --json doctor
uv run voices --json list --language English --source design --query bingo --limit 20
uv run voices --json resolve bingo
uv run voices --json show bingo_caller
uv run voices --json outputs list --voice bingo_caller --limit 20
uv run voices --json outputs show bingo_caller 20260408T120000Z__line.wav
```

- JSON success payloads write one JSON document to stdout
- human progress and diagnostics stay off stdout in JSON mode
- collection payloads use `items`, `count`, and `limit`
- product-domain failures use `{"error":{"code":"...","message":"...","exit_code":2}}`

### `doctor`

Inspect readiness without loading models.

```bash
uv run voices doctor
uv run voices --json doctor
```

- reports the library path and voice count, output root, studio bundle and FFmpeg
- reports `home`, `auth_required: false`, CLI runtime (executable, source digest, packages) and library precedence
- reports pins, not an inference test. Spark adds engine, hub, service and `refusals`. [Check the listener](docs/spark-service.md#status) separately.
- exits with the library-integrity error if the saved voice library contains invalid entries

### `languages`

Inspect the product-supported language labels.

```bash
uv run voices languages
uv run voices --json languages
```

### `design`

Create one reference voice from a VoiceDesign description.

```bash
uv run voices design \
  --id bingo_caller \
  --instruct "A woman in her sixties calling the numbers at a bingo night. Bright and carrying, brisk and a little cheeky; each number lands clean." \
  --text "Eyes down, everyone. First tonight, on its own, number seven. And next, all the fours, forty-four." \
  --language English \
  --name "Bingo Caller"
```

- `--id` must be a strict slug such as `bingo_caller` or `matteo-01`
- `--overwrite` replaces an existing saved voice at the same id
- `--instruct` says who speaks, to whom and how; it is used once
- `--text` is a typical line; its recording is saved and later lines continue from it
- `--dry-run` loads no model and writes nothing; `save` is `create`, or `refuse` for a saved id (`replace` with `--overwrite`)

### `design-batch`

Create multiple design voices from a prompt pack.

```bash
uv run voices --json design-batch examples/prompts/basic.jsonl --dry-run
```

- Supported prompt files: `.jsonl` and `.txt`
- `.txt` prompt files require `--text` as the reference line every row shares
- Comment lines starting with `#` are ignored in `.txt` prompt files
- Check each `text` and `save` in `--json` dry-run output. A missing line can pass the preview but fail at generation.
- When ready to save the batch, omit `--dry-run`. `--overwrite` replaces voices with matching ids.

### `clone review` and `clone save`

Use audio you may clone and fresh paths for the review JSON and sibling WAV.
Omit `--transcript` for an ASR draft.

```bash
uv run voices --json clone review \
  --audio ~/Downloads/recording.opus \
  --transcript "Esatta trascrizione dell'audio." \
  --language Italian \
  --review-out ./matteo-review.json
```

Listen to the 24 kHz mono WAV named by `audio_path` in the review file.
Correct `transcript` against it; don't replace the WAV. Save reads this pair,
not the import. Studio's **Clone file** is a separate review. On Spark
arrange authorized playback of the reviewed WAV elsewhere. [How reviews differ](docs/audio-inference.md#capture-and-review).

Only after approval of the take and transcript (save won't prompt):

```bash
uv run voices --json clone save \
  --review ./matteo-review.json \
  --id matteo \
  --name "Matteo"
```

`--overwrite` replaces an existing voice at that id.

### `record`

On Mac, plan microphone capture without recording:

```bash
uv run voices --json record plan --mode guided --language English
```

Guided mode targets 30 s (override the script with `--script`). In `--mode free`,
Enter ends **one take**; Ctrl-C aborts. **Either mode can restart the mic
without asking** on invalid input, including a free take under 3 s.
If only one take is allowed, don't use CLI capture.

When ready and authorized to record and clone, run `uv run voices record`
with those options, no JSON.
Choose `play` to hear the temporary take. `retry` records again; `edit` or
`accept` approves the transcript. Finishing saves a clone. With `--overwrite`
and no `--id`, the name's slug can replace an existing voice.

Spark refuses both commands. Use Studio's **Record live** instead.

### `say`

Speak immediately through macOS speakers (a Spark refuses: use `render`).

```bash
uv run voices say "Top of the shop, ninety." --voice bingo_caller
```

- without `--voice`, `say` uses the most recently created voice
- an empty library needs a voice from `design`, `clone review`/`clone save` or `record` first
- text must be non-empty after trimming
- `say` plays a temporary WAV, not a saved output pair

### `render`

Render a WAV plus JSON sidecar.

```bash
uv run voices render bingo_caller "Top of the shop, ninety."
uv run voices render bingo_caller --text-file ./line.txt --play
```

- `--text-file` reads render text from a file instead of a positional argument
- `--out-dir` chooses a Mac's output root (default `./outputs`); a Spark saves only to its service's outputs
- Mac `--play` runs after saving; check the pair even if playback fails. Spark refuses playback.
- `--model-revision` selects a full 40-hex Base revision, by default the home's pin; a Spark accepts only its pin
- schema-v2 sidecars keep `base_model_revision` and generation-time `runtime`; older ones leave them unknown, never reconstructed

### `transcribe` and `align`

`transcribe` recognizes speech from WAV alone; `align` estimates times for
supplied words without verifying speech. Neither publishes a render or voice.
Spark keeps job data. See [commands, pins and audio identity](docs/audio-inference.md).

### `service`, `serve`, `release`, `jobs`, `model fetch`, `engine install`, `edge get`

On Spark [service management](docs/spark-service.md#host-maintenance) and [engine setup](docs/spark-engine.md)
belong to the host operator. `voices release` requests idle GPU return, not
shutdown. Stop doesn't drain requests or jobs. `voices model fetch` checks
pins; `--download` needs separate download authority.
For `jobs show`, `wait`, `cancel` and recovering a lost reply **without
resubmitting**, see [Spark CLI](docs/spark-cli.md#waiting-for-a-job).

### `list`, `resolve`, `show`, `outputs`, and `delete`

Manage saved voices, resolve names to stable ids, and inspect rendered outputs.

```bash
uv run voices list
uv run voices list --language English --source design --query bingo --limit 20
uv run voices resolve bingo
uv run voices show bingo_caller
uv run voices outputs list --voice bingo_caller
uv run voices outputs show bingo_caller 20260408T120000Z__line.json
```

- `list` shows `id`, `lang`, `source` and wrapped `desc`, filtered by `--language`, `--source`, `--query`, `--limit`
- `resolve` returns one exact or unambiguous saved `voice_id`
- `show` prints the full persisted metadata plus derived `description` and `source_kind`
- `outputs list` reads persisted render sidecars under `<output root>/<voice_id>/`
- `outputs show` checks the sidecar and WAV path, not the sound or a digest of the WAV
- Preview with `uv run voices delete bingo_caller --dry-run`. Only for a confirmed deletion, replace `--dry-run` with `--yes`.

## Bundled browser studio

The studio opens with a creation path when your library is empty. With saved
voices, choose a reference, enter a line and audition it; use the Audition Board
to compare the same line across voices and retain individual performances.

- **Save preview**, **Save clip** and **Save compared clips** keep the exact
  WAVs and provenance. A repeat save reports the original result, not a fresh
  file check. [Temporary takes](docs/studio-jobs.md#kept-takes) can expire or
  be evicted early; Voices won't synthesize a replacement.
- Editing inputs keeps earlier clips and links. **Save original clip** explicitly
  retains a performance that no longer matches the current inputs.
- If a comparison fails for one voice, the other clips remain playable and
  saveable. **Retry** generates only the failed inputs, keeping successful clips
  and downloads. Changed inputs generate the missing current performances.
- Removing the last saved voice keeps session clips, board cards and downloads
  accessible; select or create a voice before generating new audio.
- **Render export** without a preview generates a new performance.
- **Cancel** requests cancellation; it cannot undo a publication.
- Drafts and board positions belong to the page, not [durable jobs](docs/studio-jobs.md).

For permitted audio, **Play source** or **Play take** and check the transcript
before saving a clone. If recording review fails, **Retry review** reuses the capture. **Download
take** before reset or close to keep a copy. Check any interrupted save
against the library or outputs.

## Saved assets

Library precedence is `--library` > `VOICES_LIBRARY` > `~/.voices`. Spark
voice commands must match the service's library. Each voice directory holds
`reference.wav`, `reference.txt` and schema-v2 `voice.json`. Overwrite stages
the replacement before swapping it in; missing, mismatched or symlinked assets
fail integrity checks.

Renders write `<output root>/<voice_id>/<timestamp>__<slug>.{wav,json}`
(default roots: Mac `./outputs`, Spark `~/.local/share/voices/outputs`).
Collisions append `-2`, `-3`, and so on to both files. The sidecar names its
matching WAV basename; writes and downloads reject symlinked or non-directory
output owners. Unsaved studio takes are not renders.

## Language handling

Supported languages: `Chinese`, `English`, `French`, `German`, `Italian`, `Japanese`, `Korean`, `Portuguese`, `Russian`, `Spanish`.

Use `--language` explicitly whenever the target spoken language is not the default `English`.

For `voices design`, `--instruct` is the VoiceDesign description. Write it in English, as the [design guide](skills/voices-local-studio/references/voice-design-best-practices.md) explains; the CLI does not validate its language.

`Auto` is an upstream Qwen capability, not a supported input here.

Local STT supports more languages, but `design`, `clone` and `record` accept only these 10, so the saved library and synthesis stay aligned.

## Prompt packs

`examples/prompts/basic.jsonl` holds two unlike voices, each with its own
reference line. Preview a pack with `design-batch --dry-run` before generating.

## Development

[Architecture](ARCH.md) describes the implementation boundaries and persisted
formats; [product scope](VISION.md) records the intended workflow and non-goals.
The [development guide](devtools/README.md) covers global installation, packaging,
model-cache recovery and opt-in real-model qualification.

`.codex/environments/environment.toml` supplies optional top-bar actions:
`Setup`, `Run Studio`, `Doctor`, `Build UI`, `Gate`, `Python Tests`, `Web Checks`
and `List Voices`. Setup follows the build-before-sync order above. These are
CLI conveniences, not a separate API; parameterized, destructive, audio-device
and model-heavy operations remain explicit commands.

Run the canonical gate from repo root:

```bash
PLAYWRIGHT_SKIP_BROWSER_GC=1 pnpm --dir web exec playwright install chromium
uv run devtools/gate.py
```

The gate builds `web/dist`, runs fixture servers and validates `skills/voices-local-studio` without touching any installed skill; models and audio devices are mocked, so passing it does not prove speech quality or mic behavior ([details](devtools/README.md#packaging-and-deterministic-gate)).

## License and assets

Original code/docs are [MIT licensed](LICENSE); [notices](NOTICE.md) identify separate terms. The UI build includes `THIRD-PARTY-LICENSES.md` for bundled dependencies. Python dependencies retain their own terms.

Model weights are separate downloads with their own licenses and model cards, selected by immutable revisions in `voices.catalog`. The source license grants no additional model, recording, voice-identity or likeness rights. Your saved voice library, recordings, reviews and generated audio are not distribution inputs.

For reproducible source or skills-only ZIPs, see
[distribution archives](devtools/README.md#distribution-archives).
