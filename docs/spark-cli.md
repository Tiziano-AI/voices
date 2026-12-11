# DGX Spark command line

On a DGX Spark the [service](spark-service.md) owns the library, the outputs, the job queue and the GPU lane, so
the command line there is its client over `127.0.0.1`. A person or an agent types the same commands as on a Mac and
gets the same JSON documents, lines and exit statuses; the work happens in the service, as [jobs](jobs.md) where a
model runs. Nothing changes on the Mac, whose commands run its engine in their own process.

| Module | Contract |
| --- | --- |
| `voices.cli_spark` | `on_spark()`; `spark_service(context, *, library=None, uses_library=True, out_dir=None) -> Remote`; the device refusals. Each command branches on `on_spark()` and renders what the service returned as the Mac renders what it computed. |
| `voices.spark.client` | `ServiceClient(port=None, *, home="spark", timeout=5.0, transport=None)`: `request(method, path, *, timeout=None, **sent)`, `connect()`, `service()`, `release()`, and `probe(port)` for status and doctor. |
| `voices.spark.follow` | `Follower(client, say=None, clock, pause)`: `run(path, body)`, `follow(view)`, `view(id)`, `cancel(id)`, `cancel_and_follow(id)`. |
| `voices.spark.remote` | `connect(*, say, library=None, uses_library=True, out_dir=None) -> Remote`: what each command asks the service. |
| `voices.cli_jobs` | `voices jobs show\|wait\|cancel <job id> [--port N]`. |

## What each command does there

| Command | On a DGX Spark |
| --- | --- |
| `list`, `resolve`, `show` | `GET /api/voices`, `GET /api/voices/{id}`; filters and matching run in the command. |
| `delete` | `GET /api/voices/{id}`, then `DELETE` naming the `generation` it read and a key of its own; a voice saved again in between is refused (`publication_conflict`), never deleted; dry runs read only. |
| `design`, `design-batch` | One `design` job, a stage per voice; the prompt file is read here. A row without a reference line fails here, as on a Mac; dry runs read the service's voice list. |
| `render` | One `render` job; the pair lands in the service's outputs and its paths are printed. |
| `clone review` | The file is the body of `POST /api/jobs/review`; the draft and the 24 kHz take come back and are written beside `--review-out` as on a Mac. |
| `clone save` | The review's WAV, id, name, transcript, language and `overwrite` go to `POST /api/clone/save-file`. |
| `transcribe`, `align` | The WAV (and the text) go to `POST /api/jobs/transcribe` or `align`; the result names the file by its path here. |
| `outputs list`, `outputs show` | `GET /api/outputs?voice=<id>[&name=<file name>]`. |
| `say`, `render --play`, `record`, `record plan` | `device_unavailable` (exit 2) before anything is asked: the words name `voices render`, the Studio in the browser, or `voices clone review --audio` for a recording made elsewhere. |
| `jobs show`, `wait`, `cancel` | [Below](#voices-jobs); they work on a Mac against `voices ui`'s Studio too. |

Every other command (`doctor`, `languages`, `service ...`, `release`, `edge get`) is unchanged;
`engine install` and `model fetch` run in their own process ([engine](spark-engine.md)).
Audio and text the person names go to the service as request bodies under the listener's
[upload rules](audio-inference.md#browser-uploads), never as paths it would open: 100 MiB per file, decoded within
60 s to at most 600 s of audio, transcription and alignment reading the 16 kHz mono WAV it decodes to; an
alignment's text is one part of at most 256 KiB.

## Refusals

- Nothing answers on the port: `service_not_running` (exit 3), naming `voices service start`.
- A service running other Voices source (its version or its source digest differs): `service_version_mismatch`
  (exit 3), naming `voices service stop`, then `voices service start`.
- A library other than the service's, by `--library` or `VOICES_LIBRARY`, for a command that reads or changes
  voices; or an `--out-dir` given that is not the service's outputs: `invalid_input` (exit 2).
- The service's own refusal is the product error it names, with the code, words and exit status the Mac's command
  gives it (`voice_already_exists` keeps the command line's `Use --overwrite to replace.`, not the Studio's way
  out); a refusal that is no product error (the request parser's, the listener's) is `invalid_input`. A failed stage
  reports its code and message, and the exit status of that code (`internal`: 5).

## Waiting for a job

A command submits under a client key of its own (`cli-<32 hex>`); the same key and request return the job already
made. It waits with `GET /api/jobs/{id}?wait=25&revision=<seen>&stalled=<seen paused>`, so each wait answers once
the job or the queue's pause changes. In human mode each change of why it waits (the jobs ahead, the GPU lane's
reasons, the paused queue's words) or of what runs is one line on stderr; in JSON mode stderr stays empty and
stdout holds one document.

A lost connection, or a server error that is no Voices refusal (a listener that stops answers its open waits 500),
is tried again every second for 120 s: a submit under the same key, a wait on the same job. Once a connection was
lost, nothing more is sent until what answers is identified again: a Voices running other source is
`service_version_mismatch`, one keeping another library or outputs than the one the command first reached is
`service_control`, and either gets nothing more. A restarted service runs the job again from its store and the
command follows it there. Past 120 s the command ends with `service_not_running`, naming `voices jobs wait <id>` for a job it was following; when the
submit's own answer was lost it knows no id and says the job may have been queued, which the Studio's queue or
`voices edge get "/api/jobs?active=true"` shows. A save or
a delete is no job: a lost answer says it may have happened and names `voices show <id>`, and nothing is sent again.

Ctrl-C asks the service to cancel the job and follows it to its end: `job_cancelled`, exit 130, saying so (whether
the service could record the cancel yet, and which voices of a design job were saved before it). A job that ended
first is reported as it ended. Ctrl-C before the submit is answered identifies the service, then looks the job up
by its key (`GET /api/jobs?client_key=`, a read) and cancels a job found; with none found the command ends
`interrupted`, exit 130, saying the service has no job from it and nothing more was sent. The service queues nothing
for a submit whose caller has gone ([job routes](studio-jobs.md)), so that answer holds. A second Ctrl-C stops following: `interrupted`, exit 130, naming `voices jobs show <id>`. A job
cancelled elsewhere ends the command with `job_cancelled`, exit 4.

## `voices jobs`

`show` prints a job's view (`--json`: the view document of [the job routes](studio-jobs.md)); `wait`
follows it to its end and exits 0 however it ended, which its view says; `cancel` asks it to stop (a waiting job
ends at once, a running one once its current step stops, a held cancel is said). A job id is 32 lowercase hex
digits. Ctrl-C during `wait` stops waiting (`interrupted`, exit 130) and leaves the job running. On a Mac they
reach the Studio on `--port` (8765 unless given), whose words name `voices ui`.
