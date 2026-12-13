# DGX Spark command line

On DGX Spark, CLI inference runs as [jobs](jobs.md) in the [service](spark-service.md) over loopback.
The service owns the library, outputs, queue and GPU lane. Mac CLI inference runs directly in its own process.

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
| `design`, `design-batch` | One `design` job for rows with reference text, one stage each. Missing text fails that row locally at generation. Dry runs read the service's voice list and can exit 0 with missing text. |
| `render` | One `render` job; the pair lands in the service's outputs and its paths are printed. |
| `clone review` | The file is the body of `POST /api/jobs/review`; the draft and the 24 kHz take come back and are written beside `--review-out` as on a Mac. |
| `clone save` | The review's WAV, id, name, transcript, language and `overwrite` go to `POST /api/clone/save-file`. |
| `transcribe`, `align` | Upload WAV for ASR or audio and supplied text for alignment. The result names the caller's file; the service hashes the upload. |
| `outputs list`, `outputs show` | `GET /api/outputs?voice=<id>[&name=<file name>]`. |
| `say`, `render --play`, `record`, `record plan` | `device_unavailable` (exit 2) before anything is asked: the words name `voices render`, the Studio in the browser, or `voices clone review --audio` for a recording made elsewhere. |
| `jobs show`, `wait`, `cancel` | [Below](#voices-jobs); they work on a Mac against `voices ui`'s Studio too. |

The [upload rules](audio-inference.md#browser-uploads) apply to bodies, never paths the service should open.
For `clone save` approve the actual CLI review WAV and transcript, not the original import or a separate
browser review. [Engine and checkpoint commands](spark-engine.md) run outside the service.

## Refusals

- `service_not_running` (exit 3): no answer, not proof the unit is stopped. `service_version_mismatch`
  (exit 3): different version or source. [Check status and listener](spark-service.md#status).
  A restart hint doesn't authorize [maintenance](spark-service.md#host-maintenance).
- A library other than the service's, by `--library` or `VOICES_LIBRARY`, for a command that reads or changes
  voices; or an `--out-dir` given that is not the service's outputs: `invalid_input` (exit 2).
- The service's own refusal is the product error it names, with the code, words and exit status the Mac's command
  gives it (`voice_already_exists` keeps the command line's `Use --overwrite to replace.`, not the Studio's way
  out); a refusal that is no product error (the request parser's, the listener's) is `invalid_input`. A failed stage
  reports its code and message, and the exit status of that code (`internal`: 5).

## Waiting for a job

A job command uses one submission key (`cli-<32 hex>`), then long-polls
`GET /api/jobs/{id}?wait=25&revision=<seen>&stalled=<seen paused>`. Progress goes to stderr in human
mode only. On connection loss it waits one second between attempts in a 120 s reconnect window, not a
total command timeout. It rechecks the listener first. Changed source or version
(`service_version_mismatch`) or changed roots (`service_control`) stop the
retry. Within that invocation a repeated submit uses the **same key and request**; a wait follows the same id.

**If the reply is lost, do not run the command again.** A new invocation makes a new key. The timeout may
name a job or, before its id is known, point to Studio's queue without printing the key. Neither the page nor
`/api/jobs?active=true` shows a complete history: the job may already have finished.

Confirm permission to inspect the results and [identify the original Studio](spark-service.md#status)
and both roots. For `edge get` check HTTP `status` and `body`, not just the command exit.

1. With the original id, use `voices --json jobs show <id>` or `voices --json jobs wait <id>`.
2. With only the original key, `voices --json edge get "/api/jobs?client_key=<key>"` looks it up without
   submitting. The response `body` lists zero or one job (possibly an eviction receipt). Follow the returned id.
3. With neither, only if allowed to read **other jobs too**, inspect `voices --json edge get /api/jobs`.
   This includes retained ended jobs, not receipt-only evictions or expired history. Never infer non-submission
   from absence or identify a job just by timing, text or the newest file.
4. Check job `state` and `cancel_held`, then **each** stage's `state`, `error` and result. A successful wait
   means it ended, not that every stage succeeded. Compare the recorded result with the actual output
   or voice. `voices --json outputs show <voice_id> <wav>` checks the sidecar and WAV path, not the WAV
   bytes. `voices --json show <voice_id>` reads the current voice, which may have changed since the job.
   If you can't establish the outcome, report it as **unknown**; don't resubmit.

Spark CLI `clone save` and `delete` are direct writes, not jobs. The CLI doesn't resend a lost request;
inspect the affected voice and reconcile the original change before deciding what happened.

Ctrl-C during the submitting command requests cancellation and follows the outcome. Before the submit reply,
it looks up the key and asks to cancel a match, without resubmitting. The [route](studio-jobs.md) checks
for disconnect in the key's turn before queuing new work. Cancellation by this interrupt gives `job_cancelled`
(130); a job that finished first keeps its result. A second interrupt stops following (`interrupted`, 130).
Cancellation elsewhere gives `job_cancelled` (4). A held cancel can be lost on restart.

## `voices jobs`

`show` prints a job's view (`--json`: the view document of [the job routes](studio-jobs.md)); `wait`
follows it to its end and exits 0 however it ended, which its view says; `cancel` asks it to stop (a waiting job
ends at once, a running one once its current step stops, a held cancel is said). A job id is 32 lowercase hex
digits. Ctrl-C during `wait` stops waiting (`interrupted`, exit 130) and leaves the job running. On a Mac they
reach the Studio on `--port` (8765 unless given), whose words name `voices ui`.
