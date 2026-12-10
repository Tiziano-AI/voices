# The Studio page and its jobs

The browser Studio (`web/src`) submits [jobs](jobs.md) and follows each to its end through the routes in
[The Studio on jobs](studio-jobs.md). This page owns how it follows them, how it tells the Studio's
own answers from what a proxy in front of it answers, and what it shows meanwhile.

## Following

Waits poll the runner on the event loop, so watching pages hold no worker thread, and end when the browser leaves.
A browser opens about six connections to one host, so `web/src/lib/jobs.ts` keeps one watch for all of a page's
jobs, shows a banner while it cannot reach the Studio, naming the home's way to bring it back (on the Mac, running
`voices ui` again), and retries after 1, 2 and then every 5 seconds; the first ask after that answers at once.

A job's `revision` never comes back with other content, across a restart too (see
[States and reasons](jobs.md#states-and-reasons)). A page that followed a job through a restart therefore asks with a
revision the restarted Studio does not hold, and gets the job's current view at once.

## Who answered

`web/src/lib/api.ts` follows no redirect and reads every answer as one of three:

| Answer | Taken as | What the page does |
| --- | --- | --- |
| The Studio's JSON, or its refusal in the `{error_code, detail}` envelope, whatever the status | The Studio's | Shows it. A refusal ends following that job, shows its detail, and is never asked again. |
| 502, 503, 504 or Cloudflare's 520 to 530 without that envelope; no answer at all | Lost: the Studio is out of reach, as behind the DGX Spark's public hostname while its service restarts | Keeps following, retries, sends owed cancels again; nothing fails. |
| A redirect; 401, 403 or 407 without that envelope; a page where JSON was expected | An access proxy asking this browser to sign in again | Says "Your sign-in to this Studio has expired. Reload this page and sign in again.", keeps following and retrying meanwhile; nothing fails. |

The Studio never redirects an API request, never asks for credentials, answers JSON wherever the page reads JSON,
and refuses only in its envelope; its own 503 is a refusal. A redirect reaches the page only as a redirect, with no
place named, so the page cannot tell which sign-in page it led to.

## What it shows

The page shows a queued job's reason, and from 5 seconds on how long it has waited, with **Cancel**, wherever the
job was started. While a job starts, runs or saves, it says so and what **Cancel** does then on this home: on the
Mac the step under way finishes and is thrown away, on the DGX Spark its worker stops at once, and a save under way
finishes and is kept; nothing after it runs. While the queue is paused, one banner gives the pause's text and each
job says it is paused, still with **Cancel**. Closing a panel, choosing another voice, removing a board card or
clearing the board cancels the jobs it started. Until the Studio records a cancel, a banner (also inside the creation
dialog) says what it owes: held cancels, which the watch follows and sends again to a Studio that restarted and
forgot them while the page is open (meanwhile such a job may run again); a cancel that could not reach the Studio,
sent again until it does; or one refused, until dismissed. A refused submit shows its detail where it was asked for, and in full above the board when
the Studio takes no new work (429, 503). The kept job folders the queue does not act on, and the interrupted saves the
Studio's start could not finish, are named in a banner, read once as the page loads.

`web/tests/studio-gateway.spec.ts` drives each kind of answer in a browser against a fixture Studio.
