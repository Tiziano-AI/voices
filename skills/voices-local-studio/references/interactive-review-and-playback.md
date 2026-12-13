# Interactive review and playback

Listen to the recorded or imported take before accepting its transcript and
saving it as a reusable voice. Recognition can help draft a transcript, but
cannot establish how the reference sounds.

## Terminal review

Mac `record` offers `play` in its transcript loop. Listen to the temporary
recording before accepting or editing the draft. `retry` records again.

CLI [file import](operator-recipes.md#clone-from-an-imported-file) instead
writes JSON and a WAV for separate review. `clone save` doesn't prompt.

## Studio review

Choose **Play take** for a recording or **Play source** for an import.
Check the words, correct the draft if needed and get approval before
**Save recording** or **Save clone**. This reviews the browser job's take,
not a CLI handoff.

## Agent-harness recipe

For [Mac microphone capture](operator-recipes.md#interactive-record-flow-in-an-agent-harness),
run `record plan` first. Spark refuses both CLI commands; use **Record live**
on the browser device.

## When review fails

- if STT is weak but playback is good, the operator may still edit the transcript confidently
- if the recording is poor, capture a better take with permission or use a better source; retrying review won't improve the audio
- if playback is unavailable, explain what's missing; don't save an unheard reference
