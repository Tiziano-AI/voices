# Operator Recipes

Resolve `command -v voices` and doctor first. All examples use the installed
canonical CLI; another project's `uv` environment is not an integration path.

## DGX Spark native service

On a DGX Spark (`voices --json doctor` reports `"home": "spark"`), `voices.service`
owns the library, outputs (`~/.local/share/voices/outputs`), job queue and GPU slot:

```bash
voices --json doctor
voices --json service status
voices service start
voices --json render <voice_id> --text-file <text-path>
voices --json jobs show <job_id>
voices --json release
```

Library, outputs and speech commands act as loopback clients of `voices.service`.
`say`, `render --play` and `record` refuse on Spark (`device_unavailable`); use
`render`, the browser Studio or `clone review --audio`. Use `voices service settle`
only when the service is stopped and `service status` reports a kept GPU grant.

## Direct local playback

When the user wants to hear something now:

1. verify readiness with `voices --json doctor`
2. inspect the saved library with `voices --json list`, narrowed to the text's language and, when useful, to a source or a word from the id, name or description
3. resolve a likely candidate with `voices --json resolve <id-or-name>` when the choice is not exact
4. read a candidate with `voices --json show <voice_id>`: `voice.reference_text` is the line the voice was saved with, and every later line continues from it. `list` cannot tell clone voices apart, because their description is only "Imported reference voice"
5. choose a suitable existing voice; if none fits and creation was not requested, offer the closest available voice or explain the need to create one before proceeding
6. use `voices say "<text>" --voice <voice_id>` for immediate playback
7. use `voices --json render <voice_id> --text-file <path>` when a file artifact also matters

```bash
voices --json list --language Italian --source design --query <word> --limit 20
voices --json resolve <id-or-name>
voices --json show <voice_id>
voices say "<text>" --voice <voice_id>
```

`list` returns `items` oldest first, each with `id`, `name`, `language`,
`source_kind`, `description` and `created_at`. `say` takes the text as its one
positional argument and `--voice` takes a voice id, not a name. Without
`--voice`, `say` speaks the most recently created voice in the library, which
is rarely the one meant: always name the voice.

A saved voice speaks its own `language` unless `say` or `render` is given
`--language`. That option changes only the language passed for this text: the
voice still continues from its saved reference line, in the language it was
saved in. Prefer a voice saved in the text's language and leave `--language`
unset; when an override is the request, listen before relying on the result.

## Persisted render and supplied-text alignment

With explicit model-inference intent:

```bash
voices --json render <voice_id> --text-file <text-path> \
  --model-revision a6eb4f68e4b056f1215157bb696209bc82a6db48
voices --json align --audio <audio-path> --text-file <text-path> \
  --language English \
  --model-revision 53c8c0e46733eec430e4b53dd6471d0e5dee45f8
```

These example revisions are for MLX; the standard shared cache resolves
immutable snapshots, never `refs/main`. DGX uses its selected retained revisions.
Render's new sidecar records its revision and observed runtime; inspect it via
`outputs show`. Alignment returns exact supplied text, original audio hash,
normalized waveform identity and `words` with `text/start/end` in seconds.
`spoken_content_verified` is false: supplied words are positioned, not
independently recognized. Times are estimator-adjusted; zero-width words are
allowed. `timing_diagnostics` is null because raw corrections are unavailable.
Do not use alignment instead of audio-only ASR or listening to assess omissions.
Neither capture nor playback is started by alignment. On MLX, Japanese requires
`nagisa` and Korean requires `soynlp`; a missing dependency fails before loading
the model. DGX keeps tokenizer dependencies in its remote runtime. Report a
missing dependency rather than silently installing packages or switching engines.

## Audio-only recognition

For a separate transcript from an existing WAV, with explicit inference intent:

```bash
voices --json transcribe --audio <wav-path> --language Italian \
  --model-revision e1f6c266914abc5a46e8756e02580f834a6cf8a7
```

Use a public language name (`English`, `Italian`, or another `languages` label),
not a language code. Check `doctor` for this home's configured ASR revision
(`model_revisions.stt` on Mac; `models.checkpoints.asr` on DGX Spark).
This command takes no supplied text and makes no clone candidate,
voice, review file, capture or playback. Retain `transcript` with its original
and normalized `audio` hashes, `model_id`, `model_revision` and `runtime` when
comparing to the intended words. Recognition differences are evidence to
review, not an automatic pronunciation or listening-quality verdict.

## Interactive record flow in an agent harness

When the agent is about to run `voices record` interactively:

1. ask the operator to choose the language first
2. run `voices --json record plan --mode guided --language <language>` or the free-mode equivalent
3. show the exact guided script for that language
4. state the actual record window or stop rule before starting capture
5. only then launch the recording command
6. after capture, make take playback explicit before transcript approval
7. never force the operator into blind transcript edits

## Clone from an imported file

When the operator already has an audio file:

1. use `voices --json clone review --audio <path> --language <language> --review-out <review.json>`
2. if no transcript exists yet, let the selected backend's STT draft it
3. inspect the review JSON and play the normalized review WAV when needed
4. save only after the operator approves audio and transcript with `voices --json clone save --review <review.json> --id <id> --name <name>`
