# State and recovery

## Check the selected installation
- Resolve the installed `voices` command and inspect doctor identity first; source docs explain behavior but do not prove the selected installation.
- On Apple Silicon Mac, MLX uses the standard shared model cache with immutable revisions; on DGX Spark, `voices.service` reads pinned checkpoints offline from DGX's hub. If installation or cache selection differs from the canonical contract, report the discrepancy; do not provision a private source/Python/venv, duplicate cache or fallback.

## Studio and Spark service lifecycle

- On a Mac, `voices ui` launches one loopback FastAPI/browser process (`127.0.0.1`, no `--host`, no `voices ui status|stop` or `/api/health`) per library/outputs pair (`studio.lock`).
- On a DGX Spark, `voices.service` (`voices service install|start|stop|status|settle|uninstall`) owns the Studio and GPU grant under systemd (`Type=notify`, `Delegate=yes`, `KillMode=mixed`). When stopped, `voices --json service status` reports whether the GPU was given back or a grant stays kept; recover a kept grant with `voices service settle` or `voices service start` (never by deleting `grant.json` or `settle.json`).
- `--port` selects the Mac listening port; `--public-origin https://<host>` admits one proxied HTTPS origin on either home.

## Runtime-state contract

- `voices doctor` checks readiness without loading a model.
- Studio runtime state belongs to its process: on a Mac the terminal session running `voices ui`, on DGX Spark `voices.service`.
- The studio runs generation, review and design as queued jobs. A waiting job shows why and for how long, and **Cancel** stops it; a save already under way finishes. Its jobs and unsaved takes survive a studio restart for a day, bounded in number and size.
- **Save preview**, board **Save clip**, **Save original clip** and **Save compared clips** retain the exact WAV bytes heard and their generation-time provenance. A take exports once; retry reuses its persisted pair. A take the studio no longer keeps fails without generating replacement audio. Partial compare saves retain successful downloads.
- A partial comparison retains playable/saveable successes; **Retry** requests only failed current inputs. A failed replacement keeps the earlier clip and its download, never presenting it as the replacement. Removing the last library voice leaves retained stage/compare/board work accessible, but new generation needs an available voice.
- A board card is one performance, not a voice slot. Freshness compares exact text, effective language, reference WAV/transcript and model against the latest observed inputs. Input edits retain old clips and links; returning to the same inputs restores freshness. **Save original clip** explicitly saves noncurrent audio. Remove/Clear wait for its save to finish. Coverage separates distinct ready, pending, failed and unattempted voices; retry failed cards explicitly.
- If generation reports changed reference/model inputs, refresh before retrying. The server rejects a mismatched selection before inference rather than silently using the replacement reference.
- An unreviewed browser recording stays in the open recording panel. If transcript review fails, retry the same take or download its bytes without recording again. Closing or resetting discards the unsaved take. This is not crash recovery.
- Closing or resetting during microphone permission retires any stream granted afterward; it cannot dismiss the browser or operating-system permission prompt.
- Saved voices remain in the library (`~/.voices` by default; on DGX Spark the service's) and rendered outputs under the home's output root (`./outputs` of the working directory on a Mac, `~/.local/share/voices/outputs` on DGX Spark).

## Recover the work

- On a Mac, if `voices ui` reports a port conflict, choose a free port or stop the terminal process that owns the port.
- If the browser bundle is missing, report the selected installation and route repair to repository materialization guidance; do not start a second implementation.
- If the library blocker appears, inspect the saved library before retrying UI launch.
- When cleanup is necessary, stop a Mac Studio in the terminal that launched `voices ui`, or a DGX Spark's with `voices service stop`.
- On DGX Spark, `service_not_running` means the service did not answer: when its message says a voice may have been saved or deleted, check with `voices --json show <voice_id>`; a job it names continues with `voices jobs wait <id>`; a job it says may have been queued shows in `voices --json edge get "/api/jobs?active=true"`; otherwise `voices service start` starts the service. `service_version_mismatch` means the service runs other Voices source: `voices service stop`, then `voices service start`. `device_unavailable` means the command needs speakers or a microphone: render, or record in the Studio's **Record live**.
