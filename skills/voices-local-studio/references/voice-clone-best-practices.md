# Voice clone best practices

## Prepare the reference

Use only a recording the operator has permission to clone. Choose one speaker
with clear, natural speech, little reverberation and no music or overlapping
voices. Avoid singing or a delivery so extreme that it would be unwanted in
later lines. Listen before spending effort on the transcript.

Mac CLI imports use local FFmpeg. Browser and Spark uploads are bounded
(100 MiB, 600 s of audio and supported decoders only). Free recording also
has a minimum; Mac `record plan` reports it.

Clean source quality matters more than meeting a hosted service's numeric
limits. [Alibaba's recording guidance](https://www.alibabacloud.com/help/en/model-studio/voice-cloning-user-guide)
offers useful preparation advice, but its upload, duration and sample-rate
requirements belong to that hosted API, not this local product. Prefer an
original recording over an upsampled or heavily compressed copy.

## Transcript quality

Use a transcript that is:

- faithful to the words actually spoken
- in the same language as the source clip
- cleaned of obvious punctuation noise only when it improves alignment
- not paraphrased

If the transcript is materially wrong, the clone path becomes less reliable even when the audio is good.

## Replace weak reference clips

Advise against cloning when the clip is:

- too short
- noisy
- reverberant or distant
- mixed with other speakers
- compressed badly
- spoken over music
- emotionally extreme in a way the user does not want baked into the reference

## Local product translation

Follow the [file import recipe](operator-recipes.md#clone-from-an-imported-file)
for the CLI pair or the browser review. Approve the actual take and words
before saving them as `reference.wav` and `reference.txt`.

## Design or clone

Choose between these paths when creating a new reusable voice is in scope. For ordinary speech, select a suitable saved voice; source-audio or style fit alone does not authorize library creation.

[Workflow recipes](workflow-recipes.md#choose-an-existing-voice-design-clone-or-record) owns the choice between an existing voice, design, clone and record. `design` saves the synthetic reference directly; it needs no second clone step.
