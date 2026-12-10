# The Studio on jobs

`voices ui` runs one `JobRunner` on the Mac's engine; `voices.edge.job_routes` is its HTTP face and
`voices.edge.job_views` shapes what it shows. Nothing else in the Studio reaches a model.

| Route | Contract |
| --- | --- |
| `POST /api/jobs/{preview,render,design}` | `{client_key, request}`; 202 with the job's view once its record is durable, never waiting for another job's flush. Every submit route, the multipart ones too, queues nothing (400) when its caller has gone by the time, in its key's turn, the job would be made. A compare is one preview job, a stage per voice; a prompt-pack run is one design job over the rows `POST /api/design/pack` parsed. |
| `POST /api/jobs/review` | Multipart take with `client_key`, language, review policy and optional transcript, name and voice id; 202. |
| `POST /api/jobs/{transcribe,align}` | Multipart clip with `client_key`, language and model revision (required to transcribe), and the text to align; a pin or text the job would refuse is refused before decoding; 202. |
| `GET /api/jobs/{id}` | The view, also of a job [removed to make room](#kept-takes) while its key's receipt is kept; with `wait` (at most 25 s) and `revision`, it answers at the next change or end. |
| `GET /api/jobs` | Kept jobs (`active=true`: unended); with `watch=<id>:<revision>,...` and `wait`, it answers once any watched job changed or is gone. Either wait also answers once the queue's pause differs from `stalled=true` or `false`, what the caller last saw: a pause records nothing, so no revision shows it. With `client_key` alone, the one job that key made (kept, or as it ended once removed to make room) or `[]`, making none; it waits for a submit of that key under way, so a caller whose submit got no answer learns whether it landed. |
| `POST /api/jobs/{id}/cancel` | Cancels per [Cancelling](jobs.md#cancelling); returns the view, `cancel_held` while the cancel is held. |
| `GET /api/jobs/{id}/stages/{i}/audio` | A kept take, whole or for one byte `Range` (206, or 416 past its end). |
| `POST /api/jobs/{id}/stages/{i}/export` | Publishes a preview take to the outputs once. |
| `POST /api/clone/save` | `{review_job_id, voice_id, name, transcript, overwrite}`: publishes a finished review's take as a voice once. |
| `POST /api/clone/save-file` | Multipart reviewed take with voice id, name, transcript, language and `overwrite`: saves it as a clone voice, as `voices clone save` does; no job. The upload is decoded once, in the bounded child, and the voice saved from that WAV. |
| `GET /api/service`, `POST /api/service/release` | Home, version, loaded source digest, library, outputs, queue counts, the pause (`queue.stalled`: `since`, `text`, or null), held cancels (`queue.cancels_held`), what the Studio leaves as it is (`queue.problems`: `folder`, `text`), being kept job folders the queue does not act on and saves a stop interrupted that it could not finish and the one public origin the listener admits besides loopback (`public_origin`, or null); release gives the accelerator back once idle (the Mac has none to give). |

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

Preview takes and review recordings stay in the store after their job ends, playable and publishable once on a
person's word: an export (`<job>.<stage>.export`) or a clone save (`<job>.<stage>.save`). The stage records what was
published with the request's digest (a save, the voice record whole), so a repeat returns that pair or voice as
recorded, after a restart too, even once the pair was moved or another voice was saved under its id; another request
against a spent take is refused. Before publishing, the stage records the intent under that purpose: the
exact record (a voice with its creation time) and its WAV, kept as `<purpose>-<index>.wav` when it is not the take
itself. A repeat after a crash publishes exactly that again and the receipt answers it, so the take ends published
once; another request replaces a waiting intent only while `publication.published` shows nothing went out. A
clone save [refused](publication.md#refused-saves) because its voice changed after it committed keeps that refusal
with the take until its job goes: the same request gets it again and changes nothing, any other is refused in plain
words (record or import the take again). A cancelled job's takes are never published.

At most 128 such jobs and 512 MiB are kept (`JobLimits`, `voices.jobs.room`), together with the recognition and
alignment jobs, counting everything such a job comes to hold: its captured files, its record, its takes, its result
and an intent's WAV. A captured file no stage reads again is removed once its stage has ended. Before a new job, a
take, a result or an intent is kept, the oldest ended jobs past the bounds go; past them a new job is refused with
`job_queue_full`, a take or a result ends its job `failed` with `job_queue_full` before anything of it is kept, and
an intent is refused, each in plain words. The room and the 8 MiB receipt cap are reserved jointly from that check
until commit (counting concurrent stage completions, take exports, remaining per-stage failure headroom and unsettled
creates), so overlapping writes never exceed disk bounds or pin a finished job above what a receipt can hold. A job
removed to make room before its 24 hours leaves its key's receipt (unreadable receipt files still count toward the
receipt cap until expiry is established): its key, its id and a repeat of its request get
the job as it ended (its takes gone, `stage_audio` 404) and nothing runs again. Ended jobs still go after 24 hours.

A review, recognition or alignment upload is decoded within its request, in a
[spool attempt](audio-inference.md#browser-uploads) that ends with the request; only the decoded WAV joins the job,
under the bounds above.

## Store and restart

Each library and outputs pair has one store, `~/.local/state/voices/studio/<pair>/jobs`, where `<pair>` is the first
16 hex digits of the SHA-256 of both resolved paths. The folder must be private to the user. The Studio holds
`studio.lock` there with `flock` while it runs, so a second Studio on the same pair is refused with `studio_in_use`;
the lock goes with the process. Holding it, a start finishes or undoes the saves a stop interrupted in the library and
outputs ([publication](publication.md#start)), then recovers per [Recovery](jobs.md#recovery): queued work runs again,
published stages never do, and kept takes stay exportable. An open page keeps following its jobs by id across the restart.
