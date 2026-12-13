# State and recovery

## Check the selected installation

- Before commands, apply the [reader check](../SKILL.md#find-the-right-home). Resolve `command -v voices`. `voices --json doctor` describes the CLI runtime without loading models; on Spark it also includes a service snapshot and startup `refusals`.
- On Apple Silicon Mac, MLX uses the standard shared model cache with immutable revisions; on DGX Spark, `voices.service` reads pinned checkpoints offline from DGX's hub. If installation or cache selection differs from the canonical contract, report the discrepancy; do not provision a private source/Python/venv, duplicate cache or fallback.

## Studio and Spark service lifecycle

Both listeners bind `127.0.0.1` (also addressed as `localhost`, not `[::1]`; no `--host`).
`--public-origin https://<host>` admits one proxied origin. It doesn't publish Studio,
configure a proxy, authenticate users or grant access.

- Mac: `voices ui` serves one library/outputs pair (`studio.lock`), with optional `--port`.
  The launching terminal owns it. No `ui status`, `ui stop` or `/api/health`.
- Spark: check `voices --json service status`. Use the ready service on port 8765.
  `service_not_running` means no answer, not necessarily stopped. Report a mismatch,
  `service_control` or `unit_file.problem`; even a working link isn't a managed unit.
- On either home inspect `voices --json edge get /api/service` (set `--base-url` for a
  different Mac port). Require `status` 200. Compare `body`'s home, version,
  `source_sha256` at startup, library, outputs and `public_origin` to the intended listener.
  Check version and digest against doctor's `runtime.voices_version` and
  `runtime.source_sha256`. The probe doesn't enforce a match.

**Spark host operator only**, with authority for the specific change:

1. Check doctor and status. Compare the unit's `public_origin.unit` with the answering
   listener's `public_origin.admitted` and the intended setting. No answer makes
   `admitted` null, not evidence that no origin is configured. Check systemd
   load and active states, `FragmentPath`, `NeedDaemonReload`, `DropInPaths` and
   effective `ExecStart` separately. `unit_file.installed` doesn't check these.
2. **Stop doesn't drain requests or jobs.** Before stop, restart, replacement or uninstall,
   coordinate quiet with submitters. Keep requests out, let work finish, reconcile
   [uncertain results](operator-recipes.md#lost-replies), then recheck activity and
   `/api/service` just before stopping. Zero `queue.waiting` and `queue.running` alone can't
   prove quiet. Resolve stalls, held cancels and problems; defer if unsure.
3. After `voices service stop` recheck status, listener, `stopped.given_back` (if present) and
   `grant.recorded` / `grant.problem`. Settle a kept grant or leftover record with
   `voices service settle` while stopped; an authorized start also settles. Never delete
   custody files. Confirm stopped and no remaining grant or problem before unit changes.
4. On `voices service install` preserve the intended `--public-origin` explicitly; omission
   removes it. Recheck the loaded unit. After `voices service start` verify zero measured
   restarts, listener identity, roots, origin, queue and grant. Even on error the service
   may be running. After `voices service uninstall` verify unit, listener and grant gone.

`voices release` asks the running service for GPU return once idle. It doesn't confirm
return, stop Studio or cancel jobs. `voices model fetch` checks pins; `--download` needs
separate download authority and an existing hub on Spark. For a missing Spark engine,
the host operator supplies trusted CPython 3.14.9 and compatible wheels matching the
shipped hashes for offline `voices engine install --wheelhouse DIR --python PATH`.
Installing the service unit supplies neither.

## Runtime-state contract

- Drafts, board positions and unreviewed capture are page state. Switching creation tabs keeps forms open; saving one can leave another draft. **Keep editing** preserves it; **Close anyway** discards the listed work. Reload doesn't restore it.
- Studio jobs survive independently on the host. **Cancel** requests a stop, not rollback. Unfinished stages may rerun after interruption; committed publications stand. A cancel held only in memory can be lost on restart.
- Save chosen takes while available. Jobs and key receipts are eligible for removal 24 hours after the job ends; bounded jobs can go earlier. An eviction receipt can identify a result but has no playable audio.
- **Save preview**, board **Save clip**, **Save original clip** and **Save compared clips** keep the exact WAV and generation-time provenance. A retained take exports once; repeating that save returns its recorded result, even if the files moved. Verify the pair. An unavailable take fails without replacement audio.
- A partial comparison retains playable/saveable successes; **Retry** requests only failed current inputs. A failed replacement keeps the earlier clip and its download, never presenting it as the replacement. Removing the last library voice leaves retained stage/compare/board work accessible, but new generation needs an available voice.
- A board card is one performance, not a voice slot. Freshness compares exact text, effective language, reference WAV/transcript and model against the latest observed inputs. Input edits retain old clips and links; returning to the same inputs restores freshness. **Save original clip** explicitly saves noncurrent audio. Remove/Clear wait for its save to finish. Coverage separates distinct ready, pending, failed and unattempted voices; retry failed cards explicitly.
- If generation reports changed reference/model inputs, refresh before retrying. The server rejects a mismatched selection before inference rather than silently using the replacement reference.
- After a failed browser recording review use **Retry review** for the same capture, or **Download take** before reset or close discards the page copy. That doesn't undo an accepted job or publication.
- Closing or resetting during microphone permission retires any stream granted afterward; it cannot dismiss the browser or operating-system permission prompt.
- Saved voices and render pairs live separately in the [host stores](local-product-contract.md#persisted-voice-layout).

## Recover the work

- On Mac use the intended Studio if it's already serving. For another pair, choose a free port; don't stop an unknown owner.
- If the browser bundle is missing, report the selected installation and route repair to repository materialization guidance; do not start a second implementation.
- For a library error, inspect only the permitted entries and reconcile the cause before relaunching.
- [Recover a lost reply](operator-recipes.md#lost-replies) against the original listener and actual result. An empty active queue never proves nothing happened.
- On `device_unavailable` use browser playback or **Record live** for the requested work. Don't generate a new performance to replay one.
