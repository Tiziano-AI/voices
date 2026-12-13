# Voices agent plugin

**Publisher:** Tiziano AI · [source and CLI setup](https://github.com/Tiziano-AI/voices)
· **License:** MIT for original code and guidance; see [notices](NOTICE.md).

Create reusable reference voices, review recordings, audition and compare real
lines, and keep the exact performance you selected as WAV plus provenance.
The `voices@tiziano-ai` plugin gives Codex or Claude Code one skill,
`voices-local-studio`. It uses the `voices` command on the machine where the
agent runs shell commands. Each machine keeps its own library, jobs and outputs.

## Before installing

- On an **Apple Silicon Mac**, the CLI uses MLX and `voices ui` serves the
  browser studio. On **DGX Spark**, the [local service](https://github.com/Tiziano-AI/voices/blob/main/docs/spark-service.md)
  runs the studio and CLI jobs with the locked CUDA engine and `gpu-slot`.
  [Runtime setup](https://github.com/Tiziano-AI/voices#requirements) covers
  Python, FFmpeg and model requirements.
- Plan disk space and free unified memory for local model inference. Consult
  the selected model's requirements; no minimum-memory configuration has been
  independently qualified by this project. There is no cloud fallback.
- Qwen model weights (MLX conversions on a Mac) and their licenses are separate
  from the plugin. On a Mac, first authorized model use may download a pinned
  snapshot from Hugging Face; a DGX Spark downloads only through
  `voices model fetch --download`.

Before inspecting command output, check who may see the host's paths and data.
Check `command -v voices` and `voices --json doctor` in the agent's environment.
Confirm the intended executable and `home`. On Spark check `voices --json service status`
and use the existing service if ready. Doctor doesn't load models or test speech.
If the command is missing, refer the host operator to
[CLI setup](https://github.com/Tiziano-AI/voices/blob/main/devtools/README.md#repository-and-global-command);
checkout setup doesn't install it.

## Install or update

Follow the [marketplace install instructions](https://github.com/Tiziano-AI/plugins#install)
for your host, substituting `voices` for `charter-skills`. Choose native or
standalone discovery, not both. For an existing plugin, use
[Update](https://github.com/Tiziano-AI/plugins#update): a Codex marketplace
upgrade can reinstall other plugins too.

In a new session, check that `voices-local-studio` comes from
`voices@tiziano-ai`. A plugin update changes guidance, not your speech
runtime. Installing the plugin runs no setup, downloader, hook, MCP server,
microphone capture, playback or inference.

## Try it

- “Find a saved voice that suits this text and the people who will hear it.”
- “Create a voice for my cooking videos and let me compare a few lines.”
- “Render this text with my selected voice and keep the WAV.”

Creating a voice saves a reusable reference. An ordinary speech request uses
an existing voice; cloning and microphone recording require that specific intent.

## Use and removal

The bundled pack audit uses only Python's standard library and runs no models.

Disabling the plugin removes its guidance from new work; an open chat may still
retain it. Uninstalling removes the host-owned plugin while preserving the CLI,
`~/.voices`, outputs, saved reviews and model checkpoints. Leave running work
alone. CLI removal, service changes and user-data deletion are separate decisions.

On Spark, `voices release` requests idle GPU return. Stopping the service
doesn't drain requests or jobs. See the bundled [service checks](skills/voices-local-studio/references/state-and-recovery.md#studio-and-spark-service-lifecycle)
and [lost reply recovery](skills/voices-local-studio/references/operator-recipes.md#lost-replies).

The repository's standalone sync is not a plugin installer and must not write
into a host's plugin cache.

## Package contract

Root `plugin.json` declares Agent Plugins 1.0.0 and OpenAI presentation metadata;
`.claude-plugin/plugin.json` supplies Claude Code identity. Both discover the
same `skills/voices-local-studio/` directory. There are no settings, service
registrations, permissions overrides or automatic effects.

Native catalog installation fetches the repository's complete developer tree
but exposes only this skill; it does not install the CLI or its dependencies.
The separately exported skills-only ZIP omits the developer sources and tests.

See [distribution archives](https://github.com/Tiziano-AI/voices/blob/main/devtools/README.md#distribution-archives) for
reproducible source and skills-only ZIPs.
