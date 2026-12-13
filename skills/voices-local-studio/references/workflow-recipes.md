# Workflow recipes

## Direct "say this" request

Use for a new performance. To replay or keep a reading the user already heard,
find the [original take](state-and-recovery.md#runtime-state-contract) instead.

After the [reader check](../SKILL.md#find-the-right-home), use
[Direct local playback](operator-recipes.md#direct-local-playback) to find and hear a suitable saved voice.
If none fits, offer the closest match or ask about creation. An empty library isn't permission to create a
voice. For a render, return the text, voice id and both verified paths.

## Design one voice

Use when a new reusable voice is part of the requested outcome and it should be described rather than captured from a recording. `design` generates a reference and saves it in the library; it is not an ephemeral speaking style. A request to create a persona or recurring narrator can authorize this naturally, without a separate confirmation ritual.

Sequence: settle who speaks, to whom, where it will be heard and in which language, and get a typical line of the real text; write the description and reference line as [Voice design](voice-design-best-practices.md) describes; read `voices --json design ... --dry-run`; run `voices design`; then play lines from the real text where they will be heard and change one thing per attempt.

## Design several voices

Use when the requested outcome includes creating several distinct new voices, not merely comparing existing ones.

Sequence: write one JSONL row per voice, each with its own speaker, listener or situation and its own reference line, as [Several voices](voice-design-best-practices.md#several-voices) describes; audit the rows; check `text` and `save` on every row of `voices --json design-batch <pack> --dry-run` (exit 0 can hide missing lines); run `voices design-batch`; then listen to the set side by side.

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

For permitted speaker audio use the [review path for that take](record-and-clone-workflow.md).
Mac `record` is interactive; `clone review` writes a handoff. Spark has no mic or speakers.
The browser's **Record live** and **Clone file** are independent review flows.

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

Use the [Studio and service lifecycle](state-and-recovery.md#studio-and-spark-service-lifecycle)
for launch, listener identity and authorized maintenance. A ready Spark needs no restart.
