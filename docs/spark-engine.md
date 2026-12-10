# Speech engine and checkpoints

The DGX Spark's worker runs on its own CPython 3.14.9 environment, the engine, never on the service's: Torch,
Transformers and the Qwen engines live there and Voices does not. It loads the pinned checkpoints by path from DGX's
Hugging Face hub. Two commands put them in place: `voices engine install` builds the engine, offline, and
`voices model fetch` reports whether each home's pinned checkpoints are whole and, with `--download`, fetches what
they lack. Doctor reports both, and the [service](spark-service.md#start) refuses to start (exit 78) without them,
naming the command. Neither command is a [client of the service](spark-cli.md): each runs in the command's own
process.

| Module | Contract |
| --- | --- |
| `voices.spark.engine_env` | `ENGINE_ID`, `PYTHON_VERSION`, `LOCK_SHA256`, `ENGINE`; `parse_lock(data, path) -> Lock`, `shipped_lock()`; `inspect_engine(path, lock=None) -> EngineReport` (`state`, `problems`, `refusal()`, `document()`), which reads and never runs anything. |
| `voices.spark.engine_install` | `install(target, wheelhouse, python, *, run, say, lock=None, sync) -> Installed`; `run_installer(argv, env, cwd, within) -> Ran`, the one place a process starts; `pip_install`, `installer_environment`. |
| `voices.checkpoints` | `home_hub(home)`, `snapshot_folder(hub, pin)`, `find_checkpoints(catalogue, hub)` and `find_checkpoint(role, pin, hub) -> Checkpoint` (`state`, `present`, `missing_files`, `refusal(words, hub)`), `complete_snapshots(catalogue, hub, download, *, create_hub, say)`, `checkpoints_document`, `downloads_disabled()`. |
| `voices.adapter.model_snapshot` | `download_snapshot(model_id, revision, hub)`: the one network fetch. |
| `voices.cli_engine` | `voices engine install`, `voices model fetch`. |

## The engine

Its lock is `voices/spark/engine_lock/f-5151.offline.txt` in this package, made from `f-5151.in` beside it: 109
wheels, among them Torch 2.15.0+cu132, Transformers 5.15.1, `qwen-tts-hf` and `faster-qwen3-tts`. Every line is
exactly `name==version --hash=sha256:<64 hex>`, each name once; an option, URL, marker, comment, blank line or second
hash is refused, so the installer is handed only pinned, hashed wheels. The code names the lock's SHA-256; a changed
lock is refused with "reinstall Voices".

The engine lives at `~/.local/share/voices/engines/f-5151-d72545d4dfa8/`: the engine's name and the first 12 hex of
its lock's SHA-256, so another lock is another folder. The worker runs its `bin/python`.

## The worker's speech engine

`voices/spark_worker/engines.py` is what the [worker](spark-worker.md#the-engines-module) runs on this engine after
`open`. It refuses to open (`engine_unavailable`) unless Torch sees a CUDA GPU. Its `identity()` gives the versions
of the packages on the inference path (Torch, cuDNN, Transformers, Accelerate, tokenizers, safetensors, Hugging Face
Hub, qwen-tts, faster-qwen3-tts, NumPy, soundfile, librosa), Torch's CUDA version and the GPU's name; `ready`'s
`executable` is this engine's `bin/python`, whose folder names the engine. Its choices follow the Spark B speed
tests of 10 December 2026:

- **Loading.** A role loads from its snapshot with `device_map="cpu"`, bfloat16, `sdpa` attention and
  `local_files_only`; each parameter and buffer is cloned out of the checkpoint's memory map, and only then does
  the model move to `cuda:0` (for speech, the model and its codec, whose `device` is then the GPU). Straight from
  the map the copy ran at 0.10 to 0.15 GiB/s (24.5 to 30.8 s for Base); this way it took 0.85 s. One tiny call
  then warms the role: "Hi." for speech (Base takes a 1 s 220 Hz tone as reference), half a second of that tone
  for recognition and alignment. The faster loop captures its CUDA graphs first. A load's facts give the loop,
  the controls below, the talker cache, the seconds to read, move and warm, and the GPU memory Torch holds.
- **Speech.** `loop` picks `faster` (faster-qwen3-tts's CUDA graphs) or `stock` (qwen-tts's own loop), both here.
  Both are non-streaming (`non_streaming_mode=True`), clone in context from the reference and its text, pad the
  reference with 0.5 s of silence (faster's `append_silence=True`; the stock loop reads the file and pads it the
  same way), and sample, unseeded, at temperature 0.9, top-k 50, top-p 1.0 and repetition penalty 1.05 (the code
  predictor at the same temperature, top-k and top-p), for at most 2048 frames (164 s; the stock checkpoints' own
  default is 8192).
- **Talker cache.** The faster loop decodes with a cache of 1024 positions, prompt plus frames: 7 % faster than
  2048 on the Spark. A prompt that leaves less room than six frames per text token goes, before decoding, to a cache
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
  keeps them in the result's runtime as `compute.controls` ([lane](spark-lane.md#the-engine)).
- cuDNN keeps Torch's default, on: in this pip Torch it works and decodes the codec 26 to 28 % faster. Nothing
  pins the process to CPUs or memory; efficiency cores alone made the stock loop 3.3 times slower.

The tests drive it against stand-ins written from the locked wheels' source. Only a run on a Spark shows what the
real libraries do with these calls: the load times, that the cloned weights give the same audio, what the tiny call
saves, real frames per text token against the estimate of six, the GPU memory of the two caches, the words Torch's
CUDA errors carry, and whether `sox` and Numba behave as read ([worker](spark-worker.md#the-engines-module)).

## `voices engine install --wheelhouse DIR --python PATH`

On a Mac it refuses with `wrong_home` (exit 2): the Mac's engine is MLX inside Voices. On a Spark, before anything
is made, it refuses (`invalid_input`, exit 2) a relative path, an interpreter that is not CPython 3.14.9 in a regular
build (asked with `-I -S`, so nothing installed runs), and a wheelhouse lacking a wheel, by file name, for any pin
(all of them named). Then it runs exactly these, each an argument vector with absolute paths, no shell, stdin
closed, as its own process group, with an environment of its own (`HOME`, `TMPDIR` and the XDG folders in a scratch
folder inside the engine, `PYTHONNOUSERSITE=1`, `LC_ALL=C.UTF-8`, `PATH=/usr/bin:/bin`, nothing of the caller's):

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
| `installed` | Receipt, interpreter and packages as the lock names | Runs nothing: `already_installed` | Starts |
| `missing` | Nothing | Builds it | Refuses, naming the command |
| `incomplete` | A folder holding Voices' inode-bound install marker (`.voices-engine-installing.json`) and no receipt: an install stopped part way | Removes it whole, builds it: `replaced_unfinished` | Refuses, naming the command |
| `damaged` | Either a verified Voices receipt (`64`-hex `lock_sha256`, `x.y.z` `python`, normalized absolute `interpreter`) whose lock, interpreter or packages drifted, or an unidentified path (no receipt or valid install marker, impossible receipt values, a link, or unreadable) | Refuses (exit 5) and leaves it as it is | Refuses: for a verified Voices engine, stop the service, remove the folder and install; for an unidentified path, leave it in place and inspect what owns it before moving or clearing it |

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

Doctor, not an `engine status` command, reports the engine: it is the one readiness read, and its `refusals` are
the service's start refusals. It reads the receipt, the interpreter's link and each `*.dist-info/METADATA`; it does
not start the interpreter, so it cannot show that Torch imports or that CUDA works. The worker's first load does.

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
rewritten. On a Mac the cache is created when missing. `HF_HUB_OFFLINE` set refuses `--download` in words. Only
`--download` reaches the network.

`--json` writes `{"home", "download", "hub", "checkpoints", "fetched", "missing"}`: each role's `model_id`,
`revision`, `snapshot`, `present`, `state` and `missing_files` (null unless the snapshot is there and recorded),
then the roles fetched now and those still not complete. Doctor's `models` is the same `hub` and `checkpoints`.

Limits: a file is checked by its size, not its hash, so a damaged file of the right size counts as whole; a hub that
an older client filled is `unrecorded` until `--download` records it, which asks the Hub for the revision's listing;
the Hugging Face client may keep its own download caches (such as Xet's) outside the hub.

## Tests

| Proves | File |
| --- | --- |
| The lock read as data, shipped as the trial's, and refused once changed; the exact installer processes and environment; receipt last; a repeat runs nothing; unfinished replaced whole; failed or stopped installs removed; differing engines refused untouched; interpreter and wheelhouse refused first; one install at a time; both homes' CLI | `test_engine_env.py` |
| The runner's real child: exactly its environment, folder and arguments, its whole group ended on a timeout; this interpreter's real `venv` and pip installing a one-wheel lock offline and refusing a wheel of another hash | `test_engine_processes.py` |
| The worker's engine against recording stand-ins: load order (on the CPU, cloned, moved, warmed), exact call arguments in both loops, the short and long talker caches, facts, every refusal and `cuda_fatal` | `test_worker_engines.py` |
| Each home's hub; `--download` asks for each pin not complete at its commit; landing elsewhere, DGX's missing hub and offline mode refused; the client asked for exactly the commit and hub | `test_model_fetch.py` |
| Each state on stand-in hub folders (whole; config only; partial weights; a link to no blob; another size; unrecorded; none), in doctor's and the command's words and JSON; `--download` completing in place, keeping every file there; a cut fetch; the real client asking only for the files a snapshot lacks; nothing downloaded without `--download` | `test_checkpoint_snapshots.py` |

The installer's processes are `tests/fakes/engine_installer.py`, which acts on disk as `venv` and pip do; the hub
folders are `tests/fakes/hub.py`, laid out as the Hugging Face client lays them out, with made-up files.
