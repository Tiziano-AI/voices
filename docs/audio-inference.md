# Existing-audio inference

`transcribe` recognizes speech from audio alone; `align` estimates timings for supplied words. Neither
changes the source, captures or plays audio, saves a library voice or publishes a review or render.
Mac CLI uses serialized MLX and may populate the shared model cache. Spark sends the input to
`voices.service` for offline inference in its [CUDA worker](spark-engine.md); decoded input goes into
the job for processing and the result is subject to [job retention](studio-jobs.md#kept-takes).

## Capture and review

Only use audio the operator may clone. Check the actual take and transcript together before saving a
clone. A supplied transcript skips ASR; otherwise ASR drafts one. The paths in `voices.workflow.clone_voice`
share the saved voice format, not a single handoff:

- **Mac `record`** requires permission for recapture. In free mode Enter ends one take; Ctrl-C aborts.
  In either mode, `InvalidInputError` during review preparation (including a free take under 3 s)
  restarts capture without asking. Choose `play` to hear the temporary WAV; `retry` records again. After approval
  `clone_reference_voice` saves the clone. `record plan` only describes capture. Spark CLI refuses both.
- **CLI import, either home:** `clone review` writes a new JSON file and a sibling 24 kHz mono WAV.
  Mac normalizes the source at 24 kHz and, if drafting, reads it separately at 16 kHz. This is **not**
  the original-file rehash check below. On Spark a review job supplies the normalized take.
  Listen to the WAV named by `audio_path` and correct `transcript` in the JSON as needed.
  `clone save` reads **that WAV**, not the original import; there's no WAV digest in the handoff or further
  approval prompt. Don't swap files. Mac uses `clone_reference_voice`; Spark uploads the reviewed WAV to
  `/api/clone/save-file` (`clone_take_voice`), not a save by review job id.
- **Browser, either home:** **Clone file** and **Record live** upload to the serving host for a
  [separate review job](studio-jobs.md#kept-takes). Play the retained take (**Play source** or **Play take**).
  **Save clone** or **Save recording** names `review_job_id`; `prepare_clone_take` uses that take, not a
  local path. This flow doesn't play or approve a CLI handoff. If recording review fails, the open panel
  can retry or download the capture before reset or close.

`record_free` requires at least 3 s before review. `record_guided` and `import` add no such minimum.

### Browser uploads

Studio clone/record audio, prompt packs and the files a DGX Spark's commands send are bounded before any workflow
runs:

- The listener caps the request at 100 MiB (`config.MAX_UPLOAD_BYTES`) plus 1 MiB for form overhead. It refuses an oversized declared length or bytes beyond either the cap or the declared length (413 `RequestTooLarge`). The file itself is limited to 100 MiB.
- One file per request. Parser limits for non-file fields: review 6, clone file save 5, prompt pack and transcribe 3 each (64 KiB per field); align 4 (256 KiB per field).
- at most `config.MAX_CONCURRENT_UPLOADS` (2) uploads run at once, and each first reserves its worst case in `config.MAX_UPLOAD_SPOOL_BYTES` (256 MiB): twice its declared length (its cap when it declares none) for the parser's copy and the attempt copy, plus the largest normalized WAV for audio. An upload that finds no slot or no room is refused unread with 429 `UploadBusy` and can be retried when others finish; the budget always holds one full upload
- the parser's copy stays in memory up to 1 MiB, then moves to an unnamed file in the system temporary folder, because Starlette gives its upload files no folder choice; it disappears when closed or when the studio process ends, and its bytes count in the budget above
- each upload is copied into its own attempt folder inside the studio process's private, lock-held temporary folder, which its request removes when it ends, whether the decoded take was queued for review, failed, or the browser left; reservation and folder last only for the request, and only the decoded WAV joins the review job. A starting studio removes the folders of studios whose process is gone, never a live studio's uploads
- audio decodes in a CPU FFmpeg child that reads only the local file through approved containers (WAV, AIFF, CAF, MP3, FLAC, Ogg, WebM, MP4/M4A, ADTS AAC) and decoders, is killed after `config.UPLOAD_DECODE_TIMEOUT_SECONDS` (60 s) and, from the moment it exists, ended and reaped on every way out of its call (its diagnostics reader failing to start included), keeps 2 KiB of diagnostics, and is refused beyond `config.MAX_UPLOAD_AUDIO_SECONDS` (600 s) or with no samples
- Clone uploads decode to a 24 kHz mono 16-bit take. ASR drafts from that take at 16 kHz. Transcription and alignment uploads decode directly to a 16 kHz mono 16-bit WAV.

Mac CLI file reads don't use these upload limits. Spark CLI sends file contents, never a path for the service
to open ([Spark CLI](spark-cli.md)).

## Audio-only transcription

Recognize words from an existing WAV without supplying the expected transcript:

```bash
voices --json transcribe --audio ./speech.wav --language English \
  --model-revision e1f6c266914abc5a46e8756e02580f834a6cf8a7
```

All three options are required. Use public language names such as `English` or
`Italian` (case-insensitive), not ISO codes. The revision must be a full
immutable 40-hex commit SHA. A Mac accepts any commit of its MLX ASR model and
fetches one it lacks on first use; `doctor` exposes the pin as `models.stt` and
`model_revisions.stt` (the examples here use the Mac's pins). A DGX Spark
accepts only its pin, `models.checkpoints.asr.revision` in `doctor`. Human mode prints
the transcript. Spark generation records worker-source/CUDA identity, not a Mac
MLX runtime; no supplied transcript is sent to ASR.

JSON returns `transcript`, normalized `language`, `model_id`, `model_revision`,
`runtime` and `audio`. CLI audio identity includes the resolved `path` and original `sha256`,
`normalized_sha256`, `normalized_dtype="<f4"`, `channels=1`, `sample_rate=16000`, `duration_seconds` and
`waveform_basis="ffmpeg-normalized-mono-pcm16-to-float32"`. The CLI checks the WAV container, not just
the extension.

For both `transcribe` and `align`:

- **Mac CLI** hashes the original file before and after FFmpeg normalization. If the hashes differ it
  refuses inference. The MLX adapters run under `serialized_mlx_runtime()`.
- **Spark CLI** sends the bytes it read. The service hashes the actual upload, checks the decoded WAV's
  digest on use and returns the original basename in the job. The CLI substitutes the caller's resolved
  path in its result. The service doesn't reopen or rehash that path.

An ASR transcript is independent recognition evidence, not a verdict on
pronunciation, delivery or listening quality. No supplied-text alignment or
segment-timing claim accompanies it.

## Supplied-text alignment

Estimate where supplied UTF-8 words fall in existing audio:

```bash
voices --json align --audio ./speech.wav --text-file ./line.txt \
  --language English \
  --model-revision 53c8c0e46733eec430e4b53dd6471d0e5dee45f8
```

This uses the home's forced aligner, not ASR:
`mlx-community/Qwen3-ForcedAligner-0.6B-bf16` on a Mac,
`Qwen/Qwen3-ForcedAligner-0.6B-hf` on a DGX Spark. Unlike `transcribe`, the
exact revision is optional and defaults to the home's pinned aligner revision;
a Spark refuses any other. JSON contains model/runtime identity, the same
original and normalized `audio` identity as transcription, exact supplied
`text`, public `language`, and `words` with `text`, `start`, `end` in seconds.

`spoken_content_verified=false`: supplied-text alignment does not prove those
words were spoken. `timing_basis="qwen-forced-aligner-estimator-adjusted"` and
`timing_diagnostics=null` remain explicit. Zero-width words are allowed; no raw
adjustment diagnostics exist. On a Mac, Japanese needs `nagisa` and Korean
`soynlp` in the Voices environment; without them alignment fails before model
loading. A DGX Spark's engine has neither, so the service refuses Japanese and
Korean alignment at submit. Both report `missing_dependency`.

## Failures and interpretation

Both commands emit the standard `error.code/message/exit_code` envelope in
global `--json` mode; stdout contains exactly one JSON document. Invalid input
fails before model loading; malformed inference results are `generation`
errors. Missing local dependencies report `missing_dependency`; undecodable or
empty audio reports `audio_conversion`. If a Spark reply is lost, the command may already have queued or
completed a job. [Recover by identity](spark-cli.md#waiting-for-a-job); a new invocation isn't a retry under
the original key.
