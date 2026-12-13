# Speech engine and checkpoints

Opening an existing [Studio](../README.md#first-saved-result) requires no install, download or restart.
For a new Spark, follow [first install](spark-service.md#first-install).

## Offline prerequisites

Provisioning belongs to the host operator. Besides the installed CLI (service runtime: CPython 3.15.2), provide FFmpeg,
the Studio bundle, a systemd user manager with cgroup2 delegation, DGX `gpu-slot` and the DGX hub. The worker
alone runs Torch, Transformers and Qwen. To build a missing engine, the operator must first stage:

- `--python PATH`: a trusted, executable regular CPython **3.14.9** (empty `sys.abiflags`) with `venv` and
  `ensurepip`. Keep this interpreter available to the resulting environment.
- `--wheelhouse DIR`: compatible wheels for **every** pin of the [shipped lock](#the-engine), including
  dependencies, with the exact hashes. Use the host's trusted package supply, not the service environment.

Voices supplies neither input. Before changing an existing installation, follow
[host maintenance](spark-service.md#host-maintenance). `voices engine install --wheelhouse DIR --python PATH`
builds offline. Separately, `voices model fetch` checks the hub; only an authorized `--download` may fetch missing checkpoint
content. It won't create a Spark hub. Both commands run outside the service. Recheck doctor's `refusals`
before starting the service.

| Module | Contract |
| --- | --- |
| `voices.spark.engine_env` | `ENGINE_ID`, `PYTHON_VERSION`, `LOCK_SHA256`, `ENGINE`; `parse_lock(data, path) -> Lock`, `shipped_lock()`; `inspect_engine(path, lock=None) -> EngineReport` (`state`, `problems`, `refusal()`, `document()`), which reads and never runs anything. |
| `voices.spark.engine_install` | `install(target, wheelhouse, python, *, run, say, lock=None, sync) -> Installed`; `run_installer(argv, env, cwd, within) -> Ran`, the one place a process starts; `pip_install`, `installer_environment`. |
| `voices.checkpoints` | `home_hub(home)`, `snapshot_folder(hub, pin)`, `find_checkpoints(catalogue, hub)` and `find_checkpoint(role, pin, hub) -> Checkpoint` (`state`, `present`, `missing_files`, `refusal(words, hub)`), `complete_snapshots(catalogue, hub, download, *, create_hub, say)`, `checkpoints_document`, `downloads_disabled()`. |
| `voices.adapter.model_snapshot` | `download_snapshot(model_id, revision, hub)`: the one network fetch. |
| `voices.cli_engine` | `voices engine install`, `voices model fetch`. |

## The engine

The worker environment lock is `voices/spark/engine_lock/f-5151.offline.txt` in this package, made from `f-5151.in` beside it: 109
wheels, among them Torch 2.15.0+cu132, Transformers 5.15.1, `qwen-tts-hf` and `faster-qwen3-tts`. Every line is
exactly `name==version --hash=sha256:<64 hex>`, each name once; an option, URL, marker, comment, blank line or second
hash is refused, so the installer is handed only pinned, hashed wheels. The code names the lock's SHA-256; a changed
lock is refused with "reinstall Voices".

The engine lives at `~/.local/share/voices/engines/f-5151-d72545d4dfa8/`: the engine's name and the first 12 hex of
its lock's SHA-256, so another lock is another folder. The worker runs its `bin/python`.

## The worker's speech engine

The [worker](spark-worker.md#barrier-open-and-requests) runs `voices/spark_worker/engines.py` on `open`.
It refuses to open (`engine_unavailable`) unless Torch sees a CUDA GPU. Its `identity()` gives the versions
of the packages on the inference path (Torch, cuDNN, Transformers, Accelerate, tokenizers, safetensors, Hugging Face
Hub, qwen-tts, faster-qwen3-tts, NumPy, soundfile, librosa), Torch's CUDA version and the GPU's name; `ready`'s
`executable` is this engine's `bin/python`, whose folder names the engine.

- **Loading.** A role loads from its snapshot with `device_map="cpu"`, bfloat16, `sdpa` attention and
  `local_files_only`; each parameter and buffer is cloned out of the checkpoint's memory map, and only then does
  the model move to `cuda:0` (for speech, the model and its codec). One tiny call
  then warms the role: "Hi." for speech (Base takes a 1 s 220 Hz tone as reference), half a second of that tone
  for recognition and alignment. The faster loop captures its CUDA graphs first. A load's facts give the loop,
  the controls below, the talker cache, the seconds to read, move and warm, and the GPU memory Torch holds.
- **Speech.** `loop` picks `faster` (faster-qwen3-tts's CUDA graphs) or `stock` (qwen-tts's own loop), both here.
  Both are non-streaming (`non_streaming_mode=True`). Design uses the instruction; Base clones in context
  from the reference and its text, padding the reference with 0.5 s of silence (faster's `append_silence=True`;
  the stock loop reads the file and pads it the same way). Both sample, unseeded, at temperature 0.9,
  top-k 50, top-p 1.0 and repetition penalty 1.05 (the code
  predictor at the same temperature, top-k and top-p), for at most 2048 frames (164 s; the stock checkpoints' own
  default is 8192).
- **Talker cache.** The faster loop decodes with a cache of 1024 positions, prompt plus frames. A prompt
  that leaves less room than six frames per text token goes, before decoding, to a cache
  of 2048, built and captured when a line first needs it and then kept; a line the short cache cut off after all is
  generated again, once, with the long one. A prompt the long cache cannot hold is `input_refused`.
- **Refused, never returned** (`output_refused`, in words a person can act on): a take of one sample (what the
  faster loop returns when it generated nothing), samples that are not numbers, a take that never reaches -60 dBFS,
  and a line cut off at its limit (the long cache's end, or 2048 frames in the stock loop). Recognition stops at
  1024 new tokens and is refused when it reaches them without ending; word times that are not numbers are refused.
  Japanese and Korean alignment are `unsupported` before the aligner is touched: the lock has neither `nagisa` nor
  `soynlp`, and the service already refuses such a job at submit. A failure Torch reports as a CUDA error or out of
  memory is `cuda_fatal`, which ends the worker.
- **Facts.** Every call reports `dtype`, `attention`, `offline`, `non_streaming_mode` and `cudnn_enabled`. Speech
  adds the loop, the sampling values, `seed`, `append_silence`, the cache, its frame limits, text tokens, prompt
  length, frames and peak; recognition its cap, `do_sample` and tokens; alignment its word count. The service
  keeps them in the result's runtime as `compute.controls` ([lane](spark-lane.md#cadences-memory-and-engine)).
- cuDNN keeps Torch's default, on. Nothing here pins the process to CPUs or memory.

These choices reflect measurements on one Spark on 10 December 2026, not performance guarantees.
Copying Base directly from the memory map took 24.5–30.8 s versus 0.85 s after cloning the weights.
The short cache was 7% faster than the long one, cuDNN sped up codec decoding by 26–28%, and
restricting the stock loop to efficiency cores made it 3.3 times slower.

Tests use stand-ins based on the locked wheels. Only a Spark run can check real audio, warm-up and load
times, frames per text token, cache memory, CUDA errors and library behavior under
[worker confinement](spark-worker.md#start-and-confinement).

## `voices engine install --wheelhouse DIR --python PATH`

A Mac refuses (`wrong_home`, exit 2): its engine is MLX. On Spark the CLI makes both paths absolute before
calling the installer. For a build, the installer checks wheel names and probes the interpreter (`-I -S`);
missing pins or the wrong interpreter give `invalid_input` (exit 2). The build uses argument vectors with
absolute paths, no shell, closed stdin, separate process groups and an isolated environment (`HOME`, `TMPDIR`
and XDG folders in engine scratch, `PYTHONNOUSERSITE=1`, `LC_ALL=C.UTF-8`, `PATH=/usr/bin:/bin`):

1. `PATH -I -m venv ENGINE`: the environment, with the pip that interpreter bundles (`ensurepip`).
2. `ENGINE/bin/python -I -m pip install --isolated --no-input --disable-pip-version-check --no-cache-dir
   --progress-bar off --no-index --find-links DIR --only-binary :all: --no-deps --require-hashes -r LOCK`.
3. `ENGINE/bin/python -I -m pip uninstall ... --yes pip`: the installer leaves.
4. The probe again with `ENGINE/bin/python`, which must run as CPython 3.14.9 with `ENGINE` as its prefix; then every
   installed distribution must be exactly the lock's, at its versions, none other.

Only then, after the disk is flushed, `voices-engine.json` is written, last and whole: `schema`, `engine`,
`lock_sha256`, `python` and `interpreter`, the file `bin/python` led to. Using the named interpreter's own `venv`
and pip trusts no second tool from `PATH`, links the environment to that interpreter's own build, and with `--no-deps`
replays the lock instead of resolving it again. pip checks every wheel against its SHA-256 and builds nothing from
source; with `--no-index` and the caller's configuration ignored, nothing reaches the network. Nothing outside the
engine's folder is written, apart from creating its parent folders.

| State | What is at the path | `engine install` | Service |
| --- | --- | --- | --- |
| `installed` | Receipt, interpreter and packages as the lock names | Runs nothing: `already_installed` | Engine check passes |
| `missing` | Nothing | Builds it | Refuses, naming the command |
| `incomplete` | A folder holding Voices' inode-bound install marker (`.voices-engine-installing.json`) and no receipt: an install stopped part way | Removes it whole, builds it: `replaced_unfinished` | Refuses, naming the command |
| `damaged` | A verified Voices receipt (`64`-hex `lock_sha256`, `x.y.z` `python`, normalized absolute `interpreter`) with drift, or an unidentified, linked or unreadable path | Refuses (exit 5), leaves it intact | Refuses. Establish ownership first. Only the host operator may replace a verified damaged engine under [service maintenance](spark-service.md#host-maintenance); leave unidentified paths alone. |

An install stages in a private random folder with its inode-bound marker first and publishes to the engine path without
replacing any existing entry. An install that fails removes only the staging folder it verified as its own and exits 5
(`engine_install_failed`) with the failing step's last lines; one stopped from outside (killed, power lost) leaves a
marked unfinished engine for the next install to replace. A directory with no receipt and no valid install marker is
never treated as disposable.
Installs into one folder take turns through a lock on its parent; a second is refused at once. Each step has a
bound (probe 30 s, `venv` and uninstall 300 s, the install 3600 s), after which its whole process group is ended.

`--json` writes `{"outcome": "installed" | "already_installed", "replaced_unfinished", "engine"}`. `engine`, also
doctor's `engine` beside its `worker_files`, holds `id`, `path`, `python`, `requires_python`, `lock_sha256`, `state`,
`interpreter` (the receipt's), `packages` (`locked`, `installed`, `missing`, `unexpected`, `other_versions` with each
`name`, `locked`, `installed`; `null` when unread) and `problems`, in words.

Doctor, not an `engine status` command, reports the engine. It reads the receipt, the interpreter's link
and each `*.dist-info/METADATA`. Its `refusals` cover missing prerequisites, not every possible startup
failure. Only running the worker can test the actual Torch and CUDA path.

## `voices model fetch [--download]`

Each home reads its catalogue's checkpoints from one hub folder: the Mac from the shared Hugging Face cache
(`HF_HUB_CACHE`), a Spark from DGX's `~/.local/share/dgx/models/hub`. When the Hugging Face client begins fetching a
revision it records every file that revision has, with its size, in `models--<org>--<name>/trees/<revision>.json`;
Voices parses that record offline in one authoritative read (never writing or guessing one), distinguishing absent or
malformed records (`unrecorded`, exit `78`) from transient I/O errors (propagated so service startup exits `75`). Each
checkpoint is in one state:

| State | When | `present` |
| --- | --- | --- |
| `complete` | `snapshots/<revision>/` holds every recorded file, through its link, as a regular file of the recorded size | true |
| `incomplete` | It lacks some: absent, a link to no blob, or another size. `missing_files` names them | false |
| `unrecorded` | The snapshot is there but no usable record of the revision is: fetched by an older client, or the record is empty, damaged or names a path outside the snapshot. Nothing says what it should hold | false |
| `missing` | No snapshot | false |

Only `complete` is ready: the service refuses (exit 78) anything else, naming the command.

Without `--download` it reads only. With it, each checkpoint that is not complete, and only those, is fetched again
with `huggingface_hub.snapshot_download(repo_id, revision=<its full commit>, cache_dir=<the hub>)`: a commit writes
no ref and `main` is never asked for. The client records the revision if it is not recorded, then fetches only the
files the snapshot lacks; a file already there is kept as it is, and no other snapshot is touched. The folder it
lands in must be the pinned snapshot, and the snapshot must then be complete, or the command exits 5
(`model_fetch_failed`) naming what it still lacks; what did arrive stays for the next run. A file there of another
size than recorded is not fetched again by the client, so it is named as such and left for a person. On a Spark the
hub is DGX's: a missing hub is refused (`invalid_input`, exit 2), never created, and nothing there is cleaned or
rewritten. On a Mac the cache is created when missing. `HF_HUB_OFFLINE` blocks `--download`.
Mac inference can also fetch a missing pin on first use.

`--json` writes `{"home", "download", "hub", "checkpoints", "fetched", "missing"}`: each role's `model_id`,
`revision`, `snapshot`, `present`, `state` and `missing_files` (null unless the snapshot is there and recorded),
then the roles fetched now and those still not complete. Doctor's `models` is the same `hub` and `checkpoints`.

Limits: a file is checked by its size, not its hash, so a damaged file of the right size counts as whole; a hub that
an older client filled is `unrecorded` until `--download` records it, which asks the Hub for the revision's listing;
the Hugging Face client may keep its own download caches (such as Xet's) outside the hub.

## Tests

| Proves | File |
| --- | --- |
| The shipped lock read as data and refused once changed; the exact installer processes and environment; receipt last; a repeat runs nothing; unfinished replaced whole; failed or stopped installs removed; differing engines refused untouched; interpreter and wheelhouse refused first; one install at a time; both homes' CLI | `test_engine_env.py` |
| The runner's real child: exactly its environment, folder and arguments, its whole group ended on a timeout; this interpreter's real `venv` and pip installing a one-wheel lock offline and refusing a wheel of another hash | `test_engine_processes.py` |
| The worker's engine against recording stand-ins: load order (on the CPU, cloned, moved, warmed), exact call arguments in both loops, the short and long talker caches, facts, every refusal and `cuda_fatal` | `test_worker_engines.py` |
| Each home's hub; `--download` asks for each pin not complete at its commit; landing elsewhere, DGX's missing hub and offline mode refused; the client asked for exactly the commit and hub | `test_model_fetch.py` |
| Each state on stand-in hub folders (whole; config only; partial weights; a link to no blob; another size; unrecorded; none), in doctor's and the command's words and JSON; `--download` completing in place, keeping every file there; a cut fetch; the real client asking only for the files a snapshot lacks; nothing downloaded without `--download` | `test_checkpoint_snapshots.py` |

The installer's processes are `tests/fakes/engine_installer.py`, which acts on disk as `venv` and pip do; the hub
folders are `tests/fakes/hub.py`, laid out as the Hugging Face client lays them out, with made-up files.
