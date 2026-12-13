# The Studio page and its jobs

The browser Studio (`web/src`) submits [jobs](jobs.md) and follows each to its end through the routes in
[The Studio on jobs](studio-jobs.md). This page owns how it follows them, how it tells the Studio's
own answers from what a proxy in front of it answers, and what it shows meanwhile.

## Page state

Switching creation tabs keeps visited forms mounted. Saving one leaves other drafts open and marks
the saved tab if it's out of view. Close, Escape and Back check for unsaved work. At
**Close without saving?**, choose **Keep editing** to return or **Close anyway** to discard the
listed work. A reload loses drafts, board positions and a capture held for retry: the queue doesn't
restore them. Closing doesn't undo an accepted save. Check the library or outputs and
[reconcile a lost reply](spark-cli.md#waiting-for-a-job) before acting.

The page watches its own jobs, not every job on the host. A [temporary take](studio-jobs.md#kept-takes)
can expire or be evicted early. Use **Save preview** to keep the exact WAV and JSON before leaving.

## Following

Waits poll the runner on the event loop, so watching pages hold no worker thread, and end when the browser leaves.
A browser opens about six connections to one host, so `web/src/lib/jobs.ts` keeps one watch for all of a page's
jobs, reports a lost connection and retries after 1, 2 and then every 5 seconds. A start hint is not
permission to change the host; check [Spark status](spark-service.md#status) first.

A job's `revision` never comes back with other content, across a restart too (see
[States and reasons](jobs.md#states-and-reasons)). A page that followed a job through a restart therefore asks with a
revision the restarted Studio does not hold, and gets the job's current view at once.

## Who answered

`web/src/lib/api.ts` follows no redirect and reads every answer as one of three:

| Answer | Taken as | What the page does |
| --- | --- | --- |
| The Studio's JSON, or its refusal in the `{error_code, detail}` envelope, whatever the status | The Studio's | Shows it. A refusal ends following that job, shows its detail, and is never asked again. |
| 502, 503, 504 or Cloudflare's 520 to 530 without that envelope; no answer | Studio out of reach | Retries the watch and sends owed cancels again. |
| A redirect; 401, 403 or 407 without that envelope; a page where JSON was expected | An access proxy asking this browser to sign in again | Asks for reload and sign-in; keeps watching meanwhile. Reload loses page state. |

The Studio never redirects an API request, never asks for credentials, answers JSON wherever the page reads JSON,
and refuses only in its envelope; its own 503 is a refusal. A redirect reaches the page only as a redirect, with no
place named, so the page cannot tell which sign-in page it led to.

## What it shows

The page shows a queued job's reason, and from 5 seconds on how long it has waited, with **Cancel**, wherever the
job was started. **Cancel** requests a stop: Mac discards the result of an in-flight call, Spark stops
its worker, and publication already under way can finish. A paused queue shows a banner and each paused
job still offers **Cancel**. Closing a panel, choosing another voice, removing a card or clearing the board
can request cancellation of associated jobs; check the outcome.

While the page stays open, it retries undelivered cancels and follows held ones, sending them again if a
restart forgot them. The job can run in the meantime. A banner, also inside the dialog, reports these cancels
and any refused cancel until dismissed. A refused submit shows its detail at the point of use and, for 429 or
503, above the board. On page load a banner identifies job folders and interrupted saves left unresolved.

`web/tests/studio-gateway.spec.ts` drives each kind of answer in a browser against a fixture Studio.
