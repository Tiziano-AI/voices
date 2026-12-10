# State and recovery

## Check the selected installation
- Resolve the installed `voices` command and inspect doctor identity first; source docs explain behavior but do not prove the selected installation.
- MLX uses the standard shared model cache with immutable revisions; explicit DGX uses retained offline checkpoints. If installation/cache selection differs from the canonical contract, report the discrepancy; do not provision a private source/Python/venv, duplicate cache or fallback.

## Interrupted DGX work

An interrupted SSH call names its retained invocation and private custody root
(default `~/.local/state/voices/compute`). Keep that identity and use the same
SSH selection and, if originally set, `--compute-state <root>`:

```bash
voices --compute dgx --dgx-host <existing-alias> --dgx-ssh-config <existing-config> \
  --json compute inspect <invocation>
voices --compute dgx --dgx-host <existing-alias> --dgx-ssh-config <existing-config> \
  --json compute collect <invocation>
```

Inspect/collect act on the original invocation: neither resubmits, falls back to
MLX, saves a voice nor publishes an output. Collection may wait and settle its
exact owned child after dead-owner cleanup failure; live or ambiguous ownership
fails closed. Already-collected local bytes must match the fetched receipt.
Keep custody intact and report unresolved ownership rather than clearing it or
starting replacement work.

Cancellation can suppress publication while accepted GPU work continues. Settle
the original invocation before further work, even for audio-only ASR/alignment;
an unknown outcome never authorizes generation again. A complete result proves
neither streaming behavior nor audible quality, and collected bytes are not a
saved library voice or published render.

## Studio and Spark service lifecycle

- On a Mac, `voices ui` launches one loopback FastAPI/browser process (`127.0.0.1`, no `--host`, no `voices ui status|stop` or `/api/health`) per library/outputs pair (`studio.lock`).
- On a DGX Spark, `voices.service` (`voices service install|start|stop|status|settle|uninstall`) owns the Studio and GPU grant under systemd (`Type=notify`, `Delegate=yes`, `KillMode=mixed`). When stopped, `voices --json service status` reports whether the GPU was given back or a grant stays kept; recover a kept grant with `voices service settle` or `voices service start` (never by deleting `grant.json` or `settle.json`).
- `--port` selects the Mac listening port; `--public-origin https://<host>` admits one proxied HTTPS origin on either home.

## Runtime-state contract

- `voices doctor` checks readiness without loading a model.
- Runtime UI state is process-owned by the terminal session running `voices ui`.
- The studio runs generation, review and design as queued jobs. A waiting job shows why and for how long, and **Cancel** stops it; a save already under way finishes. Its jobs and unsaved takes survive a studio restart for a day, bounded in number and size.
- **Save preview**, board **Save clip**, **Save original clip** and **Save compared clips** retain the exact WAV bytes heard and their generation-time provenance. A take exports once; retry reuses its persisted pair. A take the studio no longer keeps fails without generating replacement audio. Partial compare saves retain successful downloads.
- A partial comparison retains playable/saveable successes; **Retry** requests only failed current inputs. A failed replacement keeps the earlier clip and its download, never presenting it as the replacement. Removing the last library voice leaves retained stage/compare/board work accessible, but new generation needs an available voice.
- A board card is one performance, not a voice slot. Freshness compares exact text, effective language, reference WAV/transcript and model against the latest observed inputs. Input edits retain old clips and links; returning to the same inputs restores freshness. **Save original clip** explicitly saves noncurrent audio. Remove/Clear wait for its save to finish. Coverage separates distinct ready, pending, failed and unattempted voices; retry failed cards explicitly.
- If generation reports changed reference/model inputs, refresh before retrying. The server rejects a mismatched selection before inference rather than silently using the replacement reference.
- An unreviewed browser recording stays in the open recording panel. If transcript review fails, retry the same take or download its bytes without recording again. Closing or resetting discards the unsaved take. This is not crash recovery.
- Closing or resetting during microphone permission retires any stream granted afterward; it cannot dismiss the browser or operating-system permission prompt.
- Saved voices and rendered outputs remain in `~/.voices` and `./outputs`.

## Recover the work

- If `voices ui` reports a port conflict, choose a free port or stop the terminal process that owns the port.
- If the browser bundle is missing, report the selected installation and route repair to repository materialization guidance; do not start a second implementation.
- If the library blocker appears, inspect the saved library before retrying UI launch.
- When cleanup is necessary, stop the terminal process that launched `voices ui`.
