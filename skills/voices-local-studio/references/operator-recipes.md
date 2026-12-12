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

Check `unit_file.problem` in service status before managing the unit. Report
an obstruction rather than replacing it: even a working link is not a Voices
installation. The service may still be running.

Library, outputs and inference commands act as loopback clients of `voices.service`.
Leave `--library`, `VOICES_LIBRARY` and `--out-dir` unset: another library or
outputs folder than the service's is refused (`invalid_input`). There are no
speakers or microphone: `say`, `render --play`, `record` and `record plan` refuse
(`device_unavailable`). Render instead: the Studio does not list CLI renders, so
the operator downloads the WAV from the Studio's address at
`/api/outputs/<voice_id>/<wav name>`,
or speaks the line in the Studio. The operator records in the Studio's
**Record live**, or uploads a recording in its **Clone file**, which also plays
the take for approval; `clone review --audio` imports a file already on the
Spark, whose review WAV nothing there can play.

If `doctor` lists `refusals`, the service cannot start. For a missing speech
engine or checkpoint, with the operator's installation intent,
`voices engine install --wheelhouse <dir> --python <cpython-3.14.9>` and
`voices model fetch --download` supply them. A command that runs a job and
loses the service retries for 120 s under its own client key, so nothing is
queued twice; it then ends with `service_not_running`. Read its message before
sending anything again:

- it names `voices jobs wait <id>`: the service kept that job, so follow it
- it says a job may have been queued (the submit's own answer was lost): look
  for it with `voices --json edge get "/api/jobs?active=true"` or in the
  Studio's queue; the same check finds a job whose command was killed
- it says a voice may have been saved or deleted (never resent): check with
  `voices --json show <voice_id>`
- it names nothing: `voices service start`

`service_control` on a reconnect means another Voices now answers on the port;
stop and report it.

Use `voices service settle` only when the service is stopped and
`service status` reports a kept GPU grant.

## Direct local playback

For a new reading, not a replay of a [particular take](state-and-recovery.md#runtime-state-contract):

1. verify readiness with `voices --json doctor`
2. inspect the saved library with `voices --json list`, narrowed to the text's language and, when useful, to a source or a word from the id, name or description
3. resolve a likely candidate with `voices --json resolve <id-or-name>` when the choice is not exact
4. read a candidate with `voices --json show <voice_id>`: `voice.reference_text` is the line the voice was saved with, and every later line continues from it. `list` cannot tell clone voices apart, because their description is only "Imported reference voice"
5. choose a suitable existing voice; if none fits and creation was not requested, offer the closest available voice or explain the need to create one before proceeding
6. choose **one**: on Mac, `voices say "<text>" --voice <voice_id>` for playback only, or `voices --json render <voice_id> --text-file <path> --play` to save and play that same WAV. On [DGX Spark](#dgx-spark-native-service), render without `--play` or audition in the browser.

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

These example revisions are the Mac's pins; a Mac resolves any full commit
through the shared Hugging Face cache, never `refs/main`. On DGX Spark leave
`--model-revision` out or give its pin from `doctor` (`models.checkpoints`):
it has no other revision and refuses one.
Render's new sidecar records its revision and observed runtime; inspect it via
`outputs show`. Alignment returns exact supplied text, original audio hash,
normalized waveform identity and `words` with `text/start/end` in seconds.
`spoken_content_verified` is false: supplied words are positioned, not
independently recognized. Times are estimator-adjusted; zero-width words are
allowed. `timing_diagnostics` is null because raw corrections are unavailable.
Do not use alignment instead of audio-only ASR or listening to assess omissions.
Neither capture nor playback is started by alignment. On a Mac, Japanese requires
`nagisa` and Korean requires `soynlp`; a missing one fails before loading the
model. A DGX Spark's engine has neither, so it always refuses Japanese and Korean
alignment. Both report `missing_dependency`: report it rather than silently
installing packages or switching engines.

## Audio-only recognition

For a separate transcript from an existing WAV, with explicit inference intent:

```bash
voices --json transcribe --audio <wav-path> --language Italian \
  --model-revision e1f6c266914abc5a46e8756e02580f834a6cf8a7
```

Use a public language name (`English`, `Italian`, or another `languages` label),
not a language code. Check `doctor` for this home's configured ASR revision
(`model_revisions.stt` on Mac; `models.checkpoints.asr.revision` on DGX Spark).
This command takes no supplied text and makes no clone candidate,
voice, review file, capture or playback. Retain `transcript` with its original
and normalized `audio` hashes, `model_id`, `model_revision` and `runtime` when
comparing to the intended words. Recognition differences are evidence to
review, not an automatic pronunciation or listening-quality verdict.

## Interactive record flow in an agent harness

When the agent is about to run `voices record` interactively on a Mac (a DGX
Spark refuses `record` and `record plan`; capture there goes through the Studio's
**Record live** or a file imported as below):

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
2. if no transcript exists yet, leave out `--transcript` and this home's ASR drafts it
3. inspect the review JSON and play the normalized review WAV when needed (on a DGX Spark the operator reviews and plays the take in the Studio's **Clone file** instead)
4. save only after the operator approves audio and transcript with `voices --json clone save --review <review.json> --id <id> --name <name>`
