# DGX Spark worker

On the DGX Spark home one worker process is the only thing that imports Torch or holds GPU memory. The service starts
it inside its grant's delegated cgroup `C/worker-<grant>`, binds it, sends it one call at a time and ends its whole
cgroup; the worker publishes nothing. Its four files ship in the Voices wheel under `voices/spark_worker/` and run on
the [engine](spark-engine.md)'s CPython 3.14.9, which has Torch and no Voices:

| File | Owns |
| --- | --- |
| `protocol.py` | Protocol v1: frames, exact shapes in both directions, codes, exit statuses, WAV layout and the `Engine` interface. Imported by the service as `voices.spark_worker.protocol` and loaded by path in the worker. |
| `confine.py` | Worker self-confinement before `hello`: writes own PID to the inherited `cgroup.procs` fd, verifies `/proc/self/cgroup` matches the expected cgroup, closes the fd and sets `PR_SET_NO_NEW_PRIVS`. |
| `main.py` | Process bootstrap: flags/args/root checks, confinement, stdio isolation, `hello` barrier, loading `engines.py` on `open`, request loop and safe file I/O. |
| `engines.py` | The [speech engine](spark-engine.md#the-workers-speech-engine): each role on the GPU, calls, facts and refusals. |

All four import only the standard library at import time, never `voices.*`, and stay valid Python 3.14 (checked as
3.14 by Ruff and Basedpyright while the rest of Voices is 3.15).

## Start and confinement

The service runs `<engine python> -I -B -S <voices>/spark_worker/main.py <engines> <procs-fd> <cgroup>` directly (no
shell), in its own session/process group, with the worker's root as working directory and only stdio, `lock_fd`
(`model.lock`) and `<procs-fd>` (opened on `C/worker-<grant>/cgroup.procs`) inherited. The worker refuses to start
(exit `2` before any frame) without `-I`, `-B` and `-S`, without those three arguments, when its root is not owned by
its user with mode `0700`, or when `confine.py` cannot place it into `<cgroup>` and enable `PR_SET_NO_NEW_PRIVS`.

`-I` keeps Voices and user site off `sys.path`; `-S` defers site-packages `.pth` files and `sitecustomize` until
`open`. Before reading any frame, the worker moves protocol stdin/stdout to private descriptors, points fd `1` at stderr
and fd `0` at `/dev/null`, installs no signal handler and resets `SIGTERM` to default.

## Barrier, open and requests

A frame is one UTF-8 JSON object per line, at most `1 MiB` with its newline: string keys, depth `<= 8`, finite numbers,
integers `<= 20` digits, no lone surrogates, no duplicate or unknown keys. Malformed frames raise `protocol.FrameError`
and end the worker.

1. The worker writes `{"v":1,"event":"hello","pid","pgid","python"}` after confinement and blocks on its pipe; EOF here
   exits `0` without loading `engines.py`.
2. After binding the worker, the service sends `{"op":"open","grant"}`. The worker initializes site, runs `engines.py`,
   calls `open_engine()` and replies `{"event":"ready","grant","executable","source_sha256","packages","cuda","device"}`
   (or `{"event":"fatal","code":"engine_unavailable","message"}` and exits `4`). `source_sha256` hashes `main.py`,
   `protocol.py`, `confine.py` and `engines.py` in order.
3. Sequential requests with strictly increasing integer `id`:
   - `load {id, role, model_id, revision, snapshot, loop}` (`role` in `design|base|asr|align`; `loop` `faster|stock` for
     speech else null; once per worker).
   - `design {id, call, text, instruct, language}`
   - `clone {id, call, text, language, ref, ref_sha256, ref_text, ref_text_sha256}` (`ref` is `ref-<ref_sha256>.wav`)
   - `recognize {id, call, audio, audio_sha256, language}`
   - `align {id, call, audio, audio_sha256, text, language}`
4. Results are `{"id","ok":true, ..., "seconds", "facts"}` (`design`/`clone` add `audio: "out.wav"`, `sha256`,
   `sample_rate`, `samples`; `clone` echoes reference hashes; `recognize` adds `transcript`; `align` adds `words`;
   both echo `audio_sha256`; `facts` holds at most `32` flat values). Refusals are `{"id","ok":false,"code","message"}`.

Protocol violations, requests before `open`, duplicate `open` or non-increasing `id` emit
`{"event":"fatal","code":"bad_frame","message"}` and exit `3`.

## Codes and exits

| Code | Owner | Worker afterwards |
| --- | --- | --- |
| `not_loaded`, `already_loaded`, `snapshot_unusable` | worker | keeps serving |
| `attempt_unusable`, `input_unusable`, `result_too_large` | worker | keeps serving |
| `input_refused`, `output_refused`, `unsupported` | engine | keeps serving |
| `cuda_fatal` | engine | exits `5` after reply |
| `engine_failed` | worker (unclassified engine error or invalid return) | exits `6` after reply |

Exit statuses: `0` EOF, `1` worker error, `2` refused start/confinement, `3` `bad_frame`, `4` `engine_unavailable`,
`5` `cuda_fatal`, `6` `engine_failed`, `7` broken frame pipe. The worker exits via `os._exit` so engine exit handlers
cannot stall shutdown.

## Files and environment

Frame names are base names only (`<call>` grammar or `ref-<sha256>.wav`). Under its `0700` root the worker uses:
- `calls/<call>/`: service writes `input.f32` (mono float32 LE 16 kHz); worker exclusively creates `out.wav` (mono IEEE
  float32 WAV with 18-byte `fmt` + `fact` + `data`, verified by `protocol.split_float_wav`) and removes it on error.
- `refs/ref-<sha256>.wav`: content-addressed clone reference verified by SHA-256 before passing to the engine.

Every path is opened via parent fd with `O_NOFOLLOW` (inputs also `O_NONBLOCK`), checked to be regular/directory and
hash-verified. Snapshots are read-only directories outside the root containing `config.json`.

`voices.spark.worker_root` prepares private `0700` `home/`, `cache/`, `tmp/`, `calls/`, `refs/` (clearing `calls/`,
`refs/` and `tmp/` before each worker) and supplies an isolated environment: `HOME`, `XDG_CACHE_HOME`,
`NUMBA_CACHE_DIR` (`cache/numba`), `TMPDIR`, `HF_HUB_OFFLINE=1`, `TRANSFORMERS_OFFLINE=1`, `LC_ALL=C.UTF-8`.

## Service side and cgroup2 containment

`voices.spark.custody.launch.Launch` and `voices.spark.custody.worker_pipe.WorkerPipe` own the worker from the service
side (reaping only children `Launch` spawned):

- **Placement and barrier:** `Launch.start()` creates `C/worker-<grant>`, opens its `cgroup.procs` fd, spawns the
  worker with `pass_fds=(lock_fd, procs_fd)` and closes the parent copy. `Launch.placed()` waits for the kernel's
  `C/worker-<grant>/cgroup.procs` to list the leader; `WorkerPipe.hello()` reads `hello` while the barrier stays closed.
- **Exchanges:** `WorkerPipe.open()` and `WorkerPipe.request()` write one validated frame and poll the frame pipe
  alongside exit/cancel/deadline checks, raising `PipeEnded` on EOF, protocol violation, fatal event or timeout.
- **Termination and proof:** `Launch.end()` writes `1` to `C/worker-<grant>/cgroup.kill`, terminating the leader and
  every descendant (including `setsid` or double-forked processes — a capability process-group signals lacked).
  `Launch.proved()` confirms the leader exited (via non-blocking `waitpid`/`observe`) and `C/worker-<grant>` reads
  `populated 0` with empty `cgroup.procs` on a verified cgroup2 mount before `Custodian` ever releases the GPU grant,
  reaps the leader and removes the empty cgroup directory.
- **Test stand-ins:** `tests/fakes/fake_engines.py` (stdlib engines double) and `tests/worker_launch.py` (test-only
  confinement shim; production `main.py` has zero bypass).
