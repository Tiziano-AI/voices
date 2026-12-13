# Record and clone workflow

## Saved result

- on a Mac, `record` is the easiest ingress into the clone workflow; on DGX Spark it refuses (no microphone) and the Studio's **Record live** records in the browser instead
- a successful record flow ends with a saved clone voice in the library
- imported audio and recorded audio converge on the same persisted clone contract
- CLI import has two steps: `clone review` writes the JSON and normalized WAV; `clone save` reads that pair. **Clone file** is a separate browser review and save.
- on a Mac, `record plan` is the non-interactive way to inspect scripts, timing, and stop rules before microphone capture; a DGX Spark refuses it too
- save only the operator-approved transcript; the product cannot check approval

## Guided vs free

Neither CLI mode guarantees a single take. Check the
[recapture warning](operator-recipes.md#interactive-record-flow-in-an-agent-harness)
with the operator before starting.

Use `guided` record when:

- the operator wants the easiest success path
- a curated script is acceptable
- automatic stop after the target window is helpful

Use `free` record when:

- the operator wants to improvise or speak naturally
- the clip does not fit a fixed script
- the operator wants to end each take manually

## Transcript review

Use only permitted speaker audio. Check the actual take against the supplied transcript
or ASR draft; correct it before approval. A review isn't a saved voice.

- Mac `record`: [interactive playback](interactive-review-and-playback.md#terminal-review)
  uses a temporary recording. `retry` captures a new take.
- CLI import: [review the named WAV](operator-recipes.md#clone-from-an-imported-file)
  before `clone save`. There is no interactive approval prompt.
- Browser: **Record live** sends the stopped capture for review. After a review failure,
  **Retry review** reuses it. **Download take** before reset or close if the operator
  wants those bytes. See [Studio review](interactive-review-and-playback.md#studio-review).

## Playback before approval

If the operator can't hear the actual take, explain the limitation and don't save it.

## Language choice

- language choice happens before transcription and save
- keep the public product surface aligned with the supported Voices language set
- do not widen public product language scope just because the STT runtime can do more
