# Voices Vision

## Outcome

Voices helps a solo creator build reusable voices, hear real lines side by side and keep the performance that works. Each native home runs inference and owns its library, jobs and outputs: Apple Silicon Mac (MLX, `voices ui`) or DGX Spark (`voices.service`, isolated CUDA worker over `gpu-slot`). There is no sync. In Studio the browser plays audio and captures the microphone on the client; it sends recordings to the serving home for review and saving.

A voice is a reference recording and transcript, not a trained model:

- **Design** generates and saves a synthetic reference. Listen before relying on it.
- **Clone** or **Record** uses permitted speaker audio. Check the take and approve its transcript before saving. ASR can draft words from audio; forced alignment estimates times for supplied words, not whether they were spoken.
- Audition real lines with the saved reference and compare voices on the same line. Save the chosen take as WAV plus generation-time JSON provenance. Reusing the voice generates a new performance.

## Primary users

- solo creators producing narration, character voices, and short-form spoken content
- developers and local-model users who want a scriptable on-device voice workflow
- operators maintaining a personal library of reusable reference voices under `~/.voices`

## Success criteria

- first success is complete: create or import one usable voice, audition a real line and keep the chosen WAV with provenance
- the CLI remains the canonical contract and automation surface
- the bundled local browser studio is the guided first-success surface for creation, audition, compare, and export
- the default library at `~/.voices` remains durable, legible, and recoverable
- persisted voice metadata remains explicit, validated, and stable enough for long-term local use
- transcript review, reference playback, and same-line compare make voice selection trustworthy instead of guess-driven
- voice creation and reuse work entirely on-device after the required model checkpoints are cached

## Non-goals

- hosted APIs, cloud sync, or remote multi-user serving
- speaker training pipelines, checkpoint fine-tuning, or general model provisioning/management
- DAW-style editing, timeline composition, or batch post-processing
- heavy library-management suites such as tagging, favorites, archives, or version trees beyond the current inspect, compare, and delete scope
- permanent compatibility layers for retired schemas or duplicate product paths
