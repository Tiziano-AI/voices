# The Studio on jobs

Each Mac Studio runs a `JobRunner` on MLX; Spark's [service](spark-service.md) runs one for both Studio and
[CLI inference](spark-cli.md). `voices.edge.job_routes` serves both homes; `voices.edge.job_views` shapes the views.

| Route | Contract |
| --- | --- |
| `POST /api/jobs/{preview,render,design}` | `{client_key, request}`; 202 with the durable job's view. Every submit route checks disconnect in the key's turn before making a new job (400 if gone). That check does not undo an accepted request. Compare is one preview job, a stage per voice; a prompt pack is one design job over the rows `POST /api/design/pack` parsed. |
| `POST /api/jobs/review` | Multipart take with `client_key`, language, review policy and optional transcript, name and voice id; 202. |
| `POST /api/jobs/{transcribe,align}` | Multipart clip with `client_key`, language and model revision (required to transcribe), and the text to align; a pin or text the job would refuse is refused before decoding; 202. |
| `GET /api/jobs/{id}` | The view, also of a job [removed to make room](#kept-takes) while its key's receipt is kept; with `wait` (at most 25 s) and `revision`, it answers at the next change or end. |
| `GET /api/jobs` | Retained jobs, not receipt-only evictions (`active=true` excludes ended jobs). `watch=<id>:<revision>,...` and `wait` wake on change or disappearance; either wait also wakes on a change from `stalled=true` or `false`. With `client_key` alone: after any in-flight submit for that key, its job or receipt in a list, or `[]`; creates nothing. [Lost replies](spark-cli.md#waiting-for-a-job). |
| `POST /api/jobs/{id}/cancel` | Cancels per [Cancelling](jobs.md#cancelling); returns the view, `cancel_held` while the cancel is held. |
| `GET /api/jobs/{id}/stages/{i}/audio` | A kept take, whole or for one byte `Range` (206, or 416 past its end). |
| `POST /api/jobs/{id}/stages/{i}/export` | Publishes a preview take to the outputs once. |
| `POST /api/clone/save` | `{review_job_id, voice_id, name, transcript, overwrite}`: publishes a finished review's take as a voice once. |
| `POST /api/clone/save-file` | Multipart reviewed take with voice id, name, transcript, language and `overwrite`: saves it as a clone voice, as `voices clone save` does; no job. The upload is decoded once, in the bounded child, and the voice saved from that WAV. |
| `GET /api/service`, `POST /api/service/release` | Home, version, startup source digest, library, outputs, `public_origin` and `queue` (waiting, running including publishing, ended, `stalled`, `cancels_held` and `problems` such as unreadable jobs or unfinished saves). Release requests idle GPU return; no GPU grant on Mac. |

A view carries `state`, `revision`, `cancel_requested`, `reason` (a queued job's, or `queue_stalled` with the
pause's text on every job not ended while the queue is paused), `ahead` (unended jobs submitted before it) and
`observed_at`, the Studio's clock, so the page shows how long a job has waited without trusting its own clock. A
stage carries what its kind produced (`clip`, `artifact`, `voice_id` and `voice`, the record a design saved, `review`,
`transcription` or `alignment`), projected from the job's record alone: no view reads the library or the outputs, so
a pair moved or replaced since, or a voice saved again under its id, changes nothing a job reports. Or it carries
`error {code, message}` with the product error's code, such as `input_conflict`, `voice_already_exists` or
`generation`. More than 64 unended jobs is 429 `JobQueueFullError`, an unknown job 404, a client key reused for
another request 409, a change the store cannot record 503 `JobStoreUnwritableError`.

[The Studio page](studio-page.md) owns how a page follows its jobs, tells the Studio's own answers from a proxy's
(a lost connection, an expired sign-in) and shows waits, pauses and cancels.

## Kept takes

Save a chosen preview while it is available: the export keeps that WAV and its generation-time JSON provenance,
not a new reading. Preview export (`<job>.<stage>.export`) and reviewed clone save (`<job>.<stage>.save`) each
record the request digest and publication. While the take is kept, repeating the same save returns its original
result, even after restart or if the pair moved or the voice was replaced. Verify the actual files.
A different request against a spent take is refused. Cancellation blocks new publication, not an earlier commit.

Before publishing, the stage records the intended result (including creation time for a voice) and its WAV
(`<purpose>-<index>.wav` if different from the take). After a crash the same request reconciles that intent
and its receipt under the same id. A different request can replace a pending intent only if
`publication.published` shows nothing went out. A [refusal](publication.md#refused-saves) because a voice
changed after commit stays with the take. The same request gets the same refusal; a different save requires
a new import or recording.

Preview, review, transcription and alignment share limits of 128 jobs and 512 MiB by default
(`JobLimits`, `voices.jobs.room`). These count each job’s captured files, record, takes, result
and an intent's WAV. A captured file no stage reads again is removed once its stage has ended. Before a new job, a
take, a result or an intent is kept, the oldest ended jobs past the bounds go; past them a new job is refused with
`job_queue_full`, a take or a result ends its job `failed` with `job_queue_full` before anything of it is kept, and
an intent is refused, each in plain words. The room and the 8 MiB receipt cap are reserved jointly from that check
until commit (counting concurrent stage completions, take exports, remaining per-stage failure headroom and unsettled
creates). Jobs and client-key receipts become eligible for purge 24 hours after the job ends, **not** 24 hours
after the last play or eviction. A bounded job evicted earlier leaves a receipt until expiry: id or key can
still retrieve the ended view, not playable or exportable audio (`stage_audio` 404). A repeat with the same
key and request returns that view while retained. A previously exported pair lives separately in outputs.

A review, recognition or alignment upload is decoded within its request, in a
[spool attempt](audio-inference.md#browser-uploads) that ends with the request; only the decoded WAV joins the job,
under the bounds above.

## Store and restart

- **Mac:** `~/.local/state/voices/studio/<pair>/jobs`. The pair is the first 16 hex digits of SHA-256 over
  the resolved library path, NUL and resolved outputs path (UTF-8). The private pair directory holds
  `studio.lock` beside `jobs`. A process holds `flock` for its lifetime; another Studio on that pair gets
  `studio_in_use`.
- **Spark:** `~/.local/state/voices/spark/jobs` belongs to the service, not a path pair or a CLI invocation.
  See [service custody](spark-service.md#start).

Startup reconciles [publications](publication.md#start) and [recovers jobs](jobs.md#recovery). Unfinished
stages may run again; publication reconciles by id without repeating synthesis. An open page can follow
retained jobs by id. Restart doesn't restore [page drafts](studio-page.md#page-state) or extend retention.
