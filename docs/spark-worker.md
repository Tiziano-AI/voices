# DGX Spark worker

On the DGX Spark home one worker process is the only thing that imports Torch or holds GPU memory. The service
starts it for one GPU-slot grant, binds it, sends it one call at a time and ends it; the worker publishes nothing.
Its three files ship in the Voices wheel under `voices/spark_worker/` but run on the [engine](spark-engine.md)'s CPython
3.14.9, which has Torch and no Voices:

| File | Owns |
| --- | --- |
| `protocol.py` | Protocol v1: frames, their exact shapes in both directions, codes, exit statuses, the WAV layout, and the `Engine` interface. The service imports it as `voices.spark_worker.protocol`; the worker loads it by path. |
| `main.py` | The process: descriptors, start checks, the barrier, loading the engines module after `open`, the request loop and every file it touches. |
| `engines.py` | The [speech engine](spark-engine.md#the-workers-speech-engine): each role on the GPU, its calls, facts and refusals. |

All three import only the standard library at import time, never `voices.*`, and stay valid Python 3.14: Ruff and
basedpyright check that folder as 3.14 while the package is 3.15. Importing them as package modules has no effect.
The service's side, `voices.spark.worker_process`, is [below](#the-service-side).

## Start

The service runs `<engine python> -I -B -S <voices>/spark_worker/main.py <voices>/spark_worker/engines.py`
directly (no shell or launcher), in its own process group, with the worker's root as working directory
([how](#the-service-side)). The worker refuses to start, exit status 2 before any frame, without `-I`, `-B` and
`-S`, without the engines module as its one absolute argument, or when its root is not owned by its user with no
group or other access. `-I` keeps the `voices` package and the user's site off the import path; that is why
siblings are loaded by path. `-S` keeps the engine's site-packages from running anything at start: its `.pth` files
and `sitecustomize` run only at `open`, where the worker initialises site just before it runs the engines module.

Before anything reads a frame the worker moves its real stdout and stdin to private descriptors and points fd 1 at
stderr and fd 0 at `/dev/null`, so whatever the engine prints or reads never reaches the protocol; engine output
lands, line by line, in the worker's stderr. It installs no signal handler and resets SIGTERM to its default, so
SIGTERM ends it even mid-call.

## Barrier, open and requests

A frame is one UTF-8 JSON object per line, at most 1 MiB with its newline: string keys, at most 8 levels deep,
finite numbers, integers of at most 20 digits, text without lone surrogates, no duplicate key and no key its kind
does not define. Encoding or reading a frame that breaks this, in either direction, raises `protocol.FrameError` and
nothing else; the service ends a worker that sends one (`broke_protocol`). The bound is above the plan's 64 KiB
because an alignment of the longest admitted upload (600 s) can produce more than 64 KiB of words.

1. The worker writes `{"v":1,"event":"hello","pid","pgid","python"}` and blocks on its pipe. It has imported only
   the standard library and `protocol.py`, and nothing of the engine's site has run; end of input here exits 0
   without reading the engines module.
2. After binding it, the service sends `{"op":"open","grant"}`. The worker runs the engines module, calls its
   `open_engine()` and answers `{"event":"ready","grant","executable","source_sha256","packages","cuda","device"}`,
   or `{"event":"fatal","code":"engine_unavailable","message"}` and exits 4. `source_sha256` hashes the bytes of
   `main.py`, `protocol.py` and the engines module as executed, in that order.
3. Each later request carries an integer `id` above the last and is answered before the next is read:
   - `load {id, role, model_id, revision, snapshot, loop}`: `role` is `design`, `base`, `asr` or `align`;
     `snapshot` is the absolute, normalized checkpoint directory whose name is `revision`; `loop` is `faster` or
     `stock` for `design` and `base` and null otherwise. A role loads once per worker.
   - `design {id, call, text, instruct, language}`
   - `clone {id, call, text, language, ref, ref_sha256, ref_text, ref_text_sha256}`, with `ref` exactly
     `ref-<ref_sha256>.wav`
   - `recognize {id, call, audio, audio_sha256, language}`
   - `align {id, call, audio, audio_sha256, text, language}`
4. A result is `{"id","ok":true, ..., "seconds", "facts"}`: `load` adds nothing else; `design` and `clone` add
   `audio` (`out.wav`), `sha256` of that file, `sample_rate` and `samples`, and `clone` echoes both reference
   hashes; `recognize` adds `transcript` and `align` adds `words` (`text`, `start`, `end` in seconds), both echoing
   `audio_sha256`. `facts` holds at most 32 flat values the engine reports (settings it applied, what it
   observed). A refusal is `{"id","ok":false,"code","message"}`.

A frame that breaks these rules, a request before `open`, a second `open` or an `id` not above the last gets
`{"event":"fatal","code":"bad_frame","message"}` and the worker exits 3: the stream cannot be trusted further.

## Codes and exits

| Code | Who | Worker afterwards |
| --- | --- | --- |
| `not_loaded`, `already_loaded`, `snapshot_unusable` | worker | keeps serving |
| `attempt_unusable`, `input_unusable` | worker: a folder, input or `out.wav` that is missing, a link, not plain, taken or differs from its hash | keeps serving |
| `result_too_large` | worker: the result's frame would exceed the bound | keeps serving |
| `input_refused`, `output_refused`, `unsupported` | engine | keeps serving |
| `cuda_fatal` | engine | exits 5 after the reply |
| `engine_failed` | worker: the engine raised without a code, or returned what the protocol cannot carry | exits 6 after the reply |

Exit statuses: 0 at end of input, 1 for an error in the worker itself, 2 refused start, 3 `bad_frame`, 4
`engine_unavailable`, 5 `cuda_fatal`, 6 `engine_failed`, 7 the service stopped reading frames. The worker exits
with `os._exit` so no engine exit handler can hold it; a SIGTERM or SIGKILL ends it with that signal.

## Files

Paths in frames are base names only: a call name, an input name and a reference name follow the publication-id
grammar or `ref-<sha256>.wav`, so none can be empty, hidden, `..` or nested. Under its root the worker uses:

- `calls/<call>/`: the service creates it, private, for one attempt and puts the input there (`audio`, raw mono
  float32 little-endian at 16 kHz). The worker creates `out.wav` there exclusively before the engine runs and
  removes it again unless the reply that names it is valid. `out.wav` is mono IEEE float32 with an 18-byte `fmt`
  chunk, a `fact` chunk and the data straight after; `protocol.split_float_wav` reads exactly that layout.
- `refs/ref-<sha256>.wav`: a captured reference. Its content address keeps the engine's per-path prompt cache from
  ever serving another voice. The worker verifies the bytes, then gives the engine the absolute path.

Every folder and file is opened from its parent's descriptor without following links (`O_NOFOLLOW`; inputs also
`O_NONBLOCK`, so a FIFO cannot stall it), must be a directory or regular file, and inputs must match the SHA-256
they were sent with. Snapshots are read-only model directories outside the root; the worker checks only that one
holds `config.json`, since the service starts only once each is whole ([checkpoints](spark-engine.md)). `main.py`
starts no process, downloads nothing and retries nothing; what the engine's libraries do beside it is
[below](#the-engines-module).

## The engines module

`open_engine()` returns an object with the `protocol.Engine` methods: `identity()`, `load(...)`, `design(...)`,
`clone(...)`, `recognize(...)` and `align(...)`. Audio goes in and out as float32 little-endian bytes. To refuse a
call it raises an exception whose `code` attribute is an engine refusal code or `cuda_fatal`. It may import
Torch only inside `open_engine` and what that returns.

`engines.py` is the speech engine: how it loads, warms and runs each role, what each call reports and what it
refuses are in [Speech engine](spark-engine.md#the-workers-speech-engine). Importing qwen-tts imports the `sox`
package, which runs `sox -h` once through `/bin/sh` to look for SoX; that child ends and is waited for before the
import returns. Numba compiles some of librosa's functions and keeps its cache in the root's `cache/numba`
([environment](#the-service-side)).

`tests/fakes/fake_engines.py` is a standard-library engines module for tests: driven by `fake-engine.json` in the
worker's root, it prints noise, sleeps, refuses, dies mid-call, ignores SIGTERM or returns malformed output on
demand, and logs every event to `fake-engine.log` there.

## The service side

`voices.spark.worker_process` starts, asks and ends the worker for the lane; only its `voices.spark.worker_group`
signals or reaps a worker, and nothing else in the service may reap the service's children.
`voices.spark.worker_root` owns the worker's folder (`prepare_root`) and environment (`worker_environment`).

- `spawn(python, main, engines, root, lock_fd, *, stderr=None, hello_within=10, grace=2)` makes `root` and its
  `home`, `cache`, `tmp`, `calls` and `refs` folders private (mode 0700) where missing, and refuses a link, another
  owner or another mode with `SparkStateError`. It execs `python` as an argument vector: a direct child leading its
  own process group, in `root`, with umask 077, stderr on `stderr` (the service's own when None) and no descriptor
  but the standard three and `lock_fd`, the service lock, which must be close-on-exec in the service. It returns
  once a `hello` from that very process and group arrives within `hello_within` seconds, barrier still closed; the
  lane binds its `pid`.
- The environment is exactly `worker_environment(root)`: `HOME`, `XDG_CACHE_HOME`, `NUMBA_CACHE_DIR`
  (`cache/numba`, where Numba would otherwise write beside librosa in the engine environment) and `TMPDIR` in the
  root, `HF_HUB_OFFLINE=1`, `TRANSFORMERS_OFFLINE=1`, `LC_ALL=C.UTF-8`. Nothing of the service's environment reaches the
  engine; macOS adds `__CF_USER_TEXT_ENCODING` to every process.
- `open(grant, timeout=120)` sends the one `open` and returns `ready`. The lane calls it only after the host has bound
  this worker to the grant; nothing else sends `open`.
- `request(frame, timeout)` numbers a request (ids rise from 1), checks it as the worker will, sends it and returns
  its reply within `timeout` seconds: a result, or a refusal after which the worker keeps serving. Requests go one
  at a time. While it waits it also checks every 50 ms whether the worker has exited, so a process the worker
  started that keeps its pipes open cannot hide the exit until the deadline.
- `stop(deadline)` sends SIGTERM to the worker's process group, SIGKILL after the grace (at once when only 3 s are
  left before `deadline`, a `time.monotonic` value), and [ends the rest of the group](#ending-the-whole-group) before
  it reaps the worker and returns its status. Any thread may call it; an exchange under way then ends with its
  account.

Anything else ends the worker and raises; nothing abnormal comes back as a reply:

| Raised | `ending` | When |
| --- | --- | --- |
| `WorkerGoneError`: reaped, and nothing of its process group is alive | `not_started` | The interpreter could not be executed. |
| | `exited` | It exited by itself, within the grace once its pipe closed or it gave a fatal answer: `status` is its exit status (3 to 7 [above](#codes-and-exits)) or minus the signal that ended it; after a fatal reply or event, `fatal_code` and `detail` are its code and words. |
| | `stopped` | `stop` ended it. |
| | `broke_protocol` | A hello from another process or group, a frame breaking the protocol, a reply to another request, a second answer, output while nothing was asked, or a closed pipe or fatal answer without exiting: ended as by `stop`. |
| | `overdue` | No hello, `ready` or reply in its time: ended as by `stop`. |
| `WorkerExitAmbiguousError` | | By the deadline the worker still runs, or it has exited but something in its group is still alive; or something else in this process reaped it. Its `stop` tries again. |

The lane releases a grant only once `status` is set, keeps the grant recorded and starts no other worker while an
exit is ambiguous (one `spawn` raises included, through the error's `stop`), and sends `open` only after a
validated bind. The errors' messages are for a person, such as "The speech engine did not answer within 600 s, so
Voices stopped it."

### Ending the whole group

The worker leads its own process group, and whatever it starts stays in that group unless it leaves it. "Reaped"
means that the worker has exited and that no other process of its group is alive, however it ended:

1. The worker's exit is seen without reaping it (`waitid` with `WNOWAIT`). Until it is reaped it stays a zombie,
   which keeps its process id, and so its group's (the same number), from being anyone else's. The service signals
   the group only in that time, while the worker runs or is such a zombie, under the lock its reaping takes.
2. Once the worker has exited, whatever else in its group is alive gets SIGKILL, again until nothing is. Nothing
   else joins the group meanwhile: only its members start processes in it (the service's other children could move
   into it, and never do), and on Linux a process started while the signal goes out gets it too.
3. Only then is the worker reaped. A member that has exited but whose new parent has not yet collected it (a
   zombie) holds no memory and counts as gone.

When that is not established by the deadline (`stop`'s, or the grace plus 3 s once the worker closed its pipe or
said it would stop) the ending is `WorkerExitAmbiguousError`, never `WorkerGoneError`. The worker stays an unreaped
zombie, so the next `stop` can still reach its group and only its group.

How each system answers whether anything else in the group is alive:

| | Linux (the Spark) | macOS (where the tests run) |
| --- | --- | --- |
| `kill(-group, 0)` with only the zombie worker left | Succeeds, because Linux counts a zombie as a member: it proves nothing | Fails with EPERM: macOS skips zombies |
| What the service reads | Every `/proc/<pid>/stat`: state (field 3), process group (5), threads (20). A member has exited when it is Z or X with at most one thread; a Z main thread beside running threads is alive. A `/proc` that cannot be read counts as members left. | `kill(-group, 0)`: success means something besides zombies is alive. EPERM also comes when the only members left run as another user, which the service could not signal anyway. |
| Checked here | `/proc` reading against made-up trees; the kernel behaviour in this column comes from the kernel's source, not from a run | With real processes, `tests/test_worker_group.py` |

**What group signals cannot reach.** A process that leaves the worker's group (`setsid`, `setpgid`) gets none of
these signals and the service does not see it: "reaped" says nothing about it. What covers it:

- The unit's `KillMode=control-group`: when the service stops or dies, systemd ends every process in the service's
  control group, whatever its session or group. While the service runs, nothing ends it.
- The host's GPU census: while it holds a GPU compute context, every new admission of either studio waits, and
  the host does not make its shared services yield beside it.

What does not: the host's `release`. It waits only for the bound worker's process and for GPU processes descending
from the live service; once the worker has exited, nothing links a process that left its group to the service
(orphans pass to the user's systemd manager), so `release` answers `released` while it may still hold GPU memory.
A process that left the group without a GPU context is in no census at all. `main.py` starts no process: only an
engine library that starts one and moves it out of the group meets this case.
