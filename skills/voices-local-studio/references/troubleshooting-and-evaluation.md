# Troubleshooting and evaluation

## Evaluate output by listening

Play several lines of the real text where people will hear them, not only on
the Mac's speakers; `render` writes a WAV you can play there, or say that you
could not. Listen for:

- the right person at the right distance from the listener
- pace and pauses that follow the text's own sentences
- names, numbers and terms said right
- timbre and level holding steady from line to line

For a designed voice that misses, see [Voice design](voice-design-best-practices.md#listen-and-adjust).

## Common failures

### Clone sounds poor

Likely causes:

- noisy or distant source clip
- transcript mismatch
- unstable language conditions

Try:

- replace the source clip
- fix the transcript
- use a cleaner segment

### Wrong language feel

Likely causes:

- unsupported or mismatched language label
- reference line is not in the target language
- clone transcript and desired synthesis language do not align well

Try:

- keep the product language explicit
- use a reference line in the target language
- verify the clone transcript
