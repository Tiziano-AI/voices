# Workflow recipes

## Direct "say this" request

Use for a new performance. To replay or keep a reading the user already heard,
find the [original take](state-and-recovery.md#runtime-state-contract) instead.

Sequence: run `voices --json doctor`, inspect saved voices with `voices --json list` (filtered by `--language`, `--source` or `--query`), resolve a suitable existing voice with `voices --json resolve`, read its reference line with `voices --json show <voice_id>`, then use `voices say "<text>" --voice <voice_id>` for local playback on a Mac or `voices --json render <voice_id>` for a saved artifact on either home (a DGX Spark has no speakers and refuses `say`: render, and the operator downloads the WAV or speaks the line in the Studio). [Direct local playback](operator-recipes.md#direct-local-playback) has the exact commands. If none fits, surface the actual choice: use the closest available voice or create a new reusable one. An empty library requires creation before speech, not silent permission to create. Return transcript, voice id, and output path when a file is rendered.

## Design one voice

Use when a new reusable voice is part of the requested outcome and it should be described rather than captured from a recording. `design` generates a reference and saves it in the library; it is not an ephemeral speaking style. A request to create a persona or recurring narrator can authorize this naturally, without a separate confirmation ritual.

Sequence: settle who speaks, to whom, where it will be heard and in which language, and get a typical line of the real text; write the description and reference line as [Voice design](voice-design-best-practices.md) describes; read `voices --json design ... --dry-run`; run `voices design`; then play lines from the real text where they will be heard and change one thing per attempt.

## Design several voices

Use when the requested outcome includes creating several distinct new voices, not merely comparing existing ones.

Sequence: write one JSONL row per voice, each with its own speaker, listener or situation and its own reference line, as [Several voices](voice-design-best-practices.md#several-voices) describes; audit the rows; read `voices --json design-batch <pack> --dry-run`; run `voices design-batch`; then listen to the set side by side.

## Choose an existing voice, design, clone or record

Start from the saved library. Prefer an existing saved voice when:

- a line of the real text, played in it, already suits the listener and the place where it will be heard
- the user did not ask for a new voice
- the task needs speech rather than another library asset

When creation is part of the requested outcome, a new voice is warranted when:

- no saved voice fits the listener, the place or the text
- the use needs a voice of its own, such as a recurring reader, a character or a service heard again and again
- the closest saved voice is the wrong person for this listener or place

Those fit problems can justify proposing creation; they do not by themselves authorize saving a voice. If creation is not already covered, explain the available-voice versus new-voice choice before running `design`.

Once a new reusable voice is in scope, the paths below are creation-path choices, not fallbacks from an ordinary speaking request.

Use `design` when:

- no real speaker's identity should be kept: the description and the reference line are the voice's whole source
- there is no clean source speaker

Use `clone` when:

- a real speaker identity matters
- clean audio exists
- the transcript is reliable

Use `record` when:

- the operator wants the product to capture the reference clip directly
- there is no prepared audio file yet
- you still want the saved result to become a normal reusable clone voice

For `record` and transcript-assisted clone work, capture or upload audio, play the take, inspect the STT draft, accept/retry/edit/replay, and save only after the operator approves audio and transcript. Use `clone review` plus `clone save` for imported audio and, on a Mac, `record plan` before interactive microphone capture; on DGX Spark `record` and `record plan` refuse, and the operator records in the Studio's **Record live**.

## Use `say` vs `render`

Both commands generate a new take. Use `say` when:

- you need fast ephemeral audition on this Mac (a DGX Spark has no speakers and refuses `say`)
- the user wants immediate local playback and does not need a file

Use `render` when:

- you need a new WAV to keep or hand back (add `--play` on Mac to hear that same file)
- the voice will be heard somewhere other than the Mac's speakers, so the WAV can be played there
- generation-time provenance in the JSON sidecar matters

## Use the UI

Use the UI when:

- comparing multiple saved voices quickly
- previewing references
- selecting multiple voices for one text
- exporting per-voice outputs after render
- creating a voice through the bundled `Design`, `Clone file`, or `Record live` hub
- reviewing recorded or imported takes with explicit playback before approving the transcript

The UI is helpful for browse-and-compare loops. The CLI remains canonical for controlled generation and scripting.

Studio lifecycle:

- on a Mac, start with `voices ui` on the desired port; it listens only on `127.0.0.1`, the terminal session that launched it owns the process, and an occupied port means stopping the owning process or choosing another port
- on DGX Spark, `voices.service` serves the Studio on `127.0.0.1:8765` and `voices ui` refuses: check it with `voices --json service status`, start it with `voices service start` and stop it with `voices service stop`
- do not invent `ui status`, `ui stop`, runtime lock files, or `/api/health` checks; the current product does not expose them
