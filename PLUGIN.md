# Voices agent plugin

**Publisher:** Tiziano AI · [source and CLI setup](https://github.com/Tiziano-AI/voices)
· **License:** MIT for original code and guidance; see [notices](NOTICE.md).

Create reusable reference voices, review recordings, audition and compare real
lines, and keep the exact performance you selected as WAV plus provenance.
The package adds one skill, `voices-local-studio`, to an agent host with local
shell access. The speech runtime is a separate installation on your Apple Silicon
Mac or DGX Spark.

## Before installing

- You need an **Apple Silicon Mac** or **DGX Spark**, a separately installed `voices` CLI and
  model snapshots. Python, MLX (Mac) or the locked CUDA engine (Spark), FFmpeg,
  and the runtime's other requirements belong to the CLI installation.
- Plan disk space and free unified memory for local model inference. Consult
  the selected model's requirements; no minimum-memory configuration has been
  independently qualified by this project. There is no cloud fallback.
- Qwen model weights (MLX conversions on a Mac) and their licenses are separate
  from the plugin. On a Mac, first authorized model use may download a pinned
  snapshot from Hugging Face; a DGX Spark downloads only through
  `voices model fetch --download`.
- This is guidance, not a cloud service or CLI installer. Installing it runs no
  setup, downloader, hook, MCP server, microphone capture, playback or inference.

Install the CLI independently using its source/build instructions, then resolve
`command -v voices` and run `voices --json doctor`. Doctor inspects setup without
loading a model; it does not prove inference or audible quality. On Apple Silicon
Mac, `voices ui` serves the loopback Studio; on DGX Spark, `voices.service`
(`voices service install` and `voices service start`) serves both the Studio and
CLI jobs over loopback using the locked CUDA engine and cooperative `gpu-slot`
custody. Capture, review, library, playback and saving stay local to the chosen
home.

## Try it

- “Find a saved voice that suits this text and the people who will hear it.”
- “Create a voice for my cooking videos and let me compare a few lines.”
- “Render this text with my selected voice and keep the WAV.”

Creating a voice saves a reusable reference. An ordinary speech request uses
an existing voice; cloning and microphone recording require that specific intent.

## Use and removal

The skill resolves the CLI from `PATH` and checks the selected installation.
Its bundled pack audit uses only Python's standard library and runs no models.

Disabling the plugin removes its guidance from new work; an open chat may still
retain it. Uninstalling removes the host-owned plugin while preserving the CLI,
`~/.voices`, outputs, saved reviews and model checkpoints. A running Studio or
accepted inference continues independently: stop a Mac's Studio in its owning
terminal, a DGX Spark's with `voices service stop`. CLI removal and user-data
deletion are separate operations.

Do not install both native and standalone copies of this skill in the same
host: choose one discovery owner. The repository's standalone sync is not a
plugin installer and must not write into a host's plugin cache.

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
