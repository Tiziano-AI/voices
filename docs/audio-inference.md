# Existing-audio inference

Audio-only transcription and supplied-text alignment leave source files untouched
and start neither capture nor playback. They save no voice, clone candidate,
review handoff, audio output or transcript file. On Apple Silicon Macs they run
through MLX using the standard shared Hugging Face cache and serialized MLX
runtime; on a DGX Spark they run through `voices.service`'s isolated CUDA worker
using pinned offline checkpoints ([Spark engine](spark-engine.md)).

## Capture and review

After any non-design ingress produces an audio file, both the CLI and the browser studio must call the same post-capture review owner: `voices.workflow.clone_voice`.

- `review_policy="import"` covers imported clone audio and does not enforce an extra minimum duration
- `review_policy="record_guided"` covers guided recording and reuses the same transcript-review and save path without an extra minimum
- `review_policy="record_free"` covers free recording and enforces the product minimum before transcript review is allowed
- the only legal persistence step after review is `clone_reference_voice`, so `record` and `clone` save the same persisted voice kind
- a browser review is a [job](studio-jobs.md#kept-takes) whose take saves as a voice at most once. The save runs under the take lock and is recorded in the review's stage with its request's digest, so concurrent or repeated saves return the same voice, a different save is refused, and a failed save can be retried, after a Studio restart too

### Browser uploads

Studio clone/record audio, prompt packs and the files a DGX Spark's commands send are bounded before any workflow
runs:

- the listener counts body bytes as they arrive, before multipart parsing: `config.MAX_UPLOAD_BYTES` (100 MiB) for the file plus 1 MiB for fields. A declared length past that is refused before any byte is read, and so is the first byte past it or past the declared length; oversize is 413 `RequestTooLarge` in the browser envelope. One file and at most five fields of 64 KiB
- at most `config.MAX_CONCURRENT_UPLOADS` (2) uploads run at once, and each first reserves its worst case in `config.MAX_UPLOAD_SPOOL_BYTES` (256 MiB): twice its declared length (its cap when it declares none) for the parser's copy and the attempt copy, plus the largest normalized WAV for audio. An upload that finds no slot or no room is refused unread with 429 `UploadBusy` and can be retried when others finish; the budget always holds one full upload
- the parser's copy stays in memory up to 1 MiB, then moves to an unnamed file in the system temporary folder, because Starlette gives its upload files no folder choice; it disappears when closed or when the studio process ends, and its bytes count in the budget above
- each upload is copied into its own attempt folder inside the studio process's private, lock-held temporary folder, which its request removes when it ends, whether the decoded take was queued for review, failed, or the browser left; reservation and folder last only for the request, and only the decoded WAV joins the review job. A starting studio removes the folders of studios whose process is gone, never a live studio's uploads
- audio decodes in a CPU FFmpeg child that reads only the local file through approved containers (WAV, AIFF, CAF, MP3, FLAC, Ogg, WebM, MP4/M4A, ADTS AAC) and decoders, is killed after `config.UPLOAD_DECODE_TIMEOUT_SECONDS` (60 s) and, from the moment it exists, ended and reaped on every way out of its call (its diagnostics reader failing to start included), keeps 2 KiB of diagnostics, and is refused beyond `config.MAX_UPLOAD_AUDIO_SECONDS` (600 s) or with no samples
- review, transcription and save read only the resulting 24 kHz mono 16-bit WAV, never the uploaded bytes

On a Mac, CLI `clone review --audio`, `transcribe` and `align` read the operator's own file without these upload
limits. On a DGX Spark they send it to the service under them ([Spark CLI](spark-cli.md)); there `transcribe` and
`align` read the 16 kHz mono 16-bit WAV the upload decodes to, and an alignment's text is one part of at most
256 KiB.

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
`runtime` and `audio`. The audio object contains the absolute original `path`
and `sha256`, plus `normalized_sha256`, `normalized_dtype="<f4"`, `channels=1`,
`sample_rate=16000`, `duration_seconds`, and
`waveform_basis="ffmpeg-normalized-mono-pcm16-to-float32"`. Runtime identity is
observed before inference, using the same contract as doctor, render and align.

The actual WAV container is checked before normalization; the extension alone
does not establish its type. FFmpeg normalizes in memory, and the original
file hash is checked again before inference. Changed source bytes fail closed.
On a Mac the `mlx_stt` adapter loads the snapshot and recognizes under
`serialized_mlx_runtime()`; on a DGX Spark the service's worker recognizes with
its pinned ASR checkpoint ([Spark engine](spark-engine.md)). There is no other
ASR path.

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
empty audio reports `audio_conversion`. A failed command has no library or
output mutation to reconcile; on a Mac a model snapshot may have entered the
shared cache. Retrying after correcting the reported input/setup replays no
application effect and never overwrites the source file. On a DGX Spark a
submit whose answer was lost is sent again under the command's own client key,
so the service never queues it twice; after 120 s without the service the
command ends with `service_not_running`: it names `voices jobs wait <id>` for a
job it was following, or says the job may have been queued when the submit's
own answer was lost ([Spark CLI](spark-cli.md#waiting-for-a-job)).
