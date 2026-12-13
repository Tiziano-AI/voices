# Operator Recipes

Apply the [reader check](../SKILL.md#find-the-right-home) before commands.
Use the installed CLI, not another project's `uv` environment.

## DGX Spark native service

Check `command -v voices`, `voices --json doctor` (`home: "spark"`) and
`voices --json service status`. Use the existing ready Studio. Match the
service's library (`--library` > `VOICES_LIBRARY` > `~/.voices`) and omit
`--out-dir`. For refusals, mismatch or no answer, follow
[service checks](state-and-recovery.md#studio-and-spark-service-lifecycle);
don't install, restart or switch hosts on a hint.

Spark CLI refuses `say`, `render --play`, `record` and `record plan`.
Studio doesn't list CLI renders. To hear **that** render, use its WAV at
`/api/outputs/<voice_id>/<wav name>` on the authorized Studio address.
Generating the same line in Studio is a different take.

## Lost replies

If a command dies or times out, **don't submit again**. A Spark
job command can reconnect within a 120 s window under the same key; another
invocation makes a new one. Before the submit reply the timeout can point to
Studio's queue without giving an id or key. An empty page or
`/api/jobs?active=true` misses finished work and never justifies resubmission.

[Check the listener and roots](state-and-recovery.md#studio-and-spark-service-lifecycle).
For `edge get` check HTTP `status` and `body`, not just shell success. For a
nondefault Mac Studio use `jobs … --port N` and `edge get … --base-url http://127.0.0.1:N`.

1. With the original id use `voices --json jobs show <id>` or `voices --json jobs wait <id>`.
2. With only a known original key use `voices --json edge get "/api/jobs?client_key=<key>"`.
   Follow the returned id. A receipt can outlive the audio.
3. With neither, **only if allowed to see unrelated jobs**, inspect
   `voices --json edge get /api/jobs`. This lists retained jobs including
   ended ones, not expired history or receipt-only evictions.
4. `wait` exits 0 however a job ended. Check `state`, `cancel_held` and each
   stage's `state`, `error` and result against the requested outcome. Job views
   are records, not fresh file checks. `voices --json outputs show <voice_id> <wav>`
   checks the sidecar and WAV path, not audio bytes. `voices --json show <voice_id>`
   reads the current voice, which may have changed. If still ambiguous, report
   **outcome unknown**; don't guess by text or recency.

Spark CLI `clone save` and `delete` are direct writes, not jobs: check the voice,
don't resend. Ctrl-C during a job command asks to cancel; a second interrupt
stops following. During `jobs wait` it only stops following. Use
`voices jobs cancel <id>` only when authorized and check the outcome.

## Direct local playback

For a new reading, not a replay of a [particular take](state-and-recovery.md#runtime-state-contract):

1. check setup with `voices --json doctor` (not proof of playback)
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
is rarely the one meant: always name the voice. Even with `--json`, `say` plays
a temporary WAV. `render --play` saves the pair first: if playback fails, check
outputs rather than generating again.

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

For `transcribe` and `align`, Mac CLI rehashes the original after 16 kHz normalization.
Spark hashes the upload, not a second read of the caller's path. The service
keeps job state and results; Mac inference can cache a missing model.

## Interactive record flow in an agent harness

When the agent is about to run `voices record` interactively on a Mac (a DGX
Spark refuses `record` and `record plan`; capture there goes through the Studio's
**Record live** or a file imported as below):

1. agree on the language if not already specified
2. run `voices --json record plan --mode guided --language <language>` or the free-mode equivalent
3. show the exact guided script and duration or explain free mode: Enter ends one
   take, Ctrl-C aborts. Warn that an invalid take (including a free take under
   3 s) can restart capture immediately in either mode, without another prompt.
4. only if permission covers recapture, confirm readiness and run interactive
   `voices record` with the same options; it uses a temporary WAV
5. choose `play` to hear the take before accepting or editing the transcript.
   `retry` records again. Don't confuse it with Studio's **Retry review**,
   which uses the same capture.

## Clone from an imported file

Use only audio the operator may clone. Choose **one** review path:

- **Browser:** use **Clone file**, **Play source**, check and correct the
  transcript, then **Save clone**. This saves the browser review job's take,
  not a CLI handoff.
- **CLI:** choose fresh sibling paths. Run
  `voices --json clone review --audio <path> --language <language> --review-out <review.json>`.
  Supply `--transcript` to skip ASR. Listen to the 24 kHz mono WAV named by
  `audio_path` and correct `transcript` in the JSON against it. Mac review
  can read the original separately for 16 kHz ASR; it doesn't rehash the
  import like `transcribe`. Spark can't play the handoff: arrange authorized
  playback of the actual reviewed WAV or stop before save. A new browser
  review doesn't approve it. Don't replace that WAV; the JSON has no digest.
  Only after audio and transcript approval, run
  `voices --json clone save --review <review.json> --id <id> --name <name>`.
  Save reads the reviewed WAV, not the original import, and doesn't prompt.
