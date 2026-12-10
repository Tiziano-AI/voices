# Speech engine and checkpoints

The DGX Spark's worker runs on its own CPython 3.14.9 environment, the engine, never on the service's: Torch,
Transformers and the Qwen engines live there and Voices does not. It loads the pinned checkpoints by path from DGX's
Hugging Face hub. Two commands put them in place: `voices engine install` builds the engine, offline, and
`voices model fetch` reports each home's pinned checkpoints and, with `--download`, fetches the missing ones. Doctor
reports both, and the [service](spark-service.md#start) refuses to start (exit 78) without them, naming the command.
Neither command is a [client of the service](spark-cli.md): each runs in the command's own process.

| Module | Contract |
| --- | --- |
| `voices.spark.engine_env` | `ENGINE_ID`, `PYTHON_VERSION`, `LOCK_SHA256`, `ENGINE`; `parse_lock(data, path) -> Lock`, `shipped_lock()`; `inspect_engine(path, lock=None) -> EngineReport` (`state`, `problems`, `refusal()`, `document()`), which reads and never runs anything. |
| `voices.spark.engine_install` | `install(target, wheelhouse, python, *, run, say, lock=None, sync) -> Installed`; `run_installer(argv, env, cwd, within) -> Ran`, the one place a process starts; `pip_install`, `installer_environment`. |
| `voices.checkpoints` | `home_hub(home)`, `snapshot_folder(hub, pin)`, `find_checkpoints(catalogue, hub)`, `fetch_missing(catalogue, hub, download, *, create_hub, say)`, `checkpoints_document`, `downloads_disabled()`. |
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
| `incomplete` | A folder without a receipt: an install stopped part way | Removes it whole, builds it: `replaced_unfinished` | Refuses, naming the command |
| `damaged` | A receipt, but another lock, an interpreter now elsewhere or gone, a package missing, extra or at another version, or a receipt Voices did not write | Refuses (exit 5) and leaves it as it is | Refuses: stop the service, remove the folder, install |

An install that fails removes what it built and exits 5 (`engine_install_failed`) with the failing step's last
lines; one stopped from outside (killed, power lost) leaves an unfinished engine for the next install to replace.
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
(`HF_HUB_CACHE`), a Spark from DGX's `~/.local/share/dgx/models/hub`. A checkpoint is present when
`models--<org>--<name>/snapshots/<revision>/config.json` is there, as the service and worker read it.

Without `--download` it reads only. With it, each missing checkpoint, and only those, is fetched with
`huggingface_hub.snapshot_download(repo_id, revision=<its full commit>, cache_dir=<the hub>)`: a commit writes no
ref, `main` is never asked for, files already there are kept, and the folder it lands in must be the pinned snapshot
with its `config.json`, or the command exits 5 (`model_fetch_failed`). On a Spark the hub is DGX's: a missing hub
is refused (`invalid_input`, exit 2), never created, and nothing there is cleaned or rewritten. On a Mac the cache
is created when missing. `HF_HUB_OFFLINE` set refuses `--download` in words. Only `--download` reaches the network.

`--json` writes `{"home", "download", "hub", "checkpoints", "fetched", "missing"}`: each role's `model_id`,
`revision`, `snapshot` and `present`, then the roles fetched now and those still missing. Doctor's `models` is the
same `hub` and `checkpoints`.

Limits: a snapshot whose fetch stopped after `config.json` arrived counts as present, since no per-file manifest
ships; the Hugging Face client may keep its own download caches (such as Xet's) outside the hub.

## Tests

| Proves | File |
| --- | --- |
| The lock read as data, shipped as the trial's, and refused once changed; the exact installer processes and environment; receipt last; a repeat runs nothing; unfinished replaced whole; failed or stopped installs removed; differing engines refused untouched; interpreter and wheelhouse refused first; one install at a time; both homes' CLI | `test_engine_env.py` |
| The runner's real child: exactly its environment, folder and arguments, its whole group ended on a timeout; this interpreter's real `venv` and pip installing a one-wheel lock offline and refusing a wheel of another hash | `test_engine_processes.py` |
| Each home's report changes nothing; `--download` fetches only the missing pins, at their commits, into the hub; wrong landings, DGX's missing hub and offline mode refused; the client asked for exactly the commit and hub | `test_model_fetch.py` |

The installer's processes are `tests/fakes/engine_installer.py`, which acts on disk as `venv` and pip do.
