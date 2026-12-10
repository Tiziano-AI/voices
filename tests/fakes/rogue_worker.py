"""A DGX Spark worker that misbehaves on purpose, to test the service's side of the protocol against real processes.

The service starts it exactly as it starts `main.py`: `<python> -I -B -S rogue_worker.py <engines.py>` in the worker's
root. It ignores the engines module, speaks protocol v1 frames on its real stdout and does what `rogue-worker.json`
in its root says, so a test can make it break the protocol in ways the real worker never does. At start it writes
`rogue-start.json` (its process ids, environment and open descriptors, before it opens anything itself); it appends
every line it reads after `open` to `rogue-requests.log`, and writes `rogue-stray.done` once a late stray line is out.

Plan keys, all optional:

- `ignore_term`: ignore SIGTERM from the start, so only SIGKILL ends it.
- `child`: before its hello, start a child that stays in its process group, ignores SIGTERM, holds an exclusive
  lock on `rogue-child.lock` for as long as it lives and writes `rogue-child.json` (its pid and group) once it has
  the lock; it ends by itself after `CHILD_LIFETIME` seconds, so a service that fails to end it leaks it only that
  long. `keeps_pipes` keeps the worker's frame pipes open, as a forked engine helper would; `closes_pipes` closes
  them, as a helper started with only its own descriptors would.
- `hello`: `ok`, `wrong_pid`, `wrong_pgid`, `twice`, `noise_first` (a line that is not a frame, then hello),
  `silent` (say nothing and wait), `{"raw": <hex>}` (exactly those bytes, then wait) or an integer: exit with that
  status first.
- `ready`: `ok` or `wrong_grant`.
- `replies`: one behaviour per request after `open`, in order, then `ok`: `ok`, `wrong_id`, `twice`, `noise_first`,
  `stray_later` (answer, then a stray line a moment later), `ok_then_exit` (answer, then exit 0 a moment later,
  while nothing is asked), `silent`, `cut` (half a frame, then exit 3), `huge` (over 1 MiB with no newline),
  `close_stdout` (close the frames and keep running), `fatal_stay` (a `cuda_fatal` reply, then keep running),
  `fatal_exit` (a `cuda_fatal` reply, then exit 5), `fatal_event` (a `bad_frame` event, then exit 3),
  `{"raw": <hex>}` (exactly those bytes as the answer, then keep running), or an integer: exit with that status
  without answering.

An `ok` answer is a valid result of a `load`, the one request these tests send.
"""

import fcntl
import json
import os
import signal
import stat
import sys
import time
from pathlib import Path

GRANT_ELSEWHERE = "voices-00000000-0000-4000-8000-000000000000"
PLAN_FILE = Path("rogue-worker.json")
PLAN: dict[str, object] = json.loads(PLAN_FILE.read_text()) if PLAN_FILE.exists() else {}
CHILD_LIFETIME = 20.0


def _descriptors() -> list[list[object]]:
    """Every open descriptor below 1024 with what it is: fd, device, inode and file type."""
    found: list[list[object]] = []
    for fd in range(1024):
        try:
            info = os.fstat(fd)
        except OSError:
            continue
        found.append([fd, info.st_dev, info.st_ino, stat.S_IFMT(info.st_mode)])
    return found


def _line(frame: dict[str, object]) -> bytes:
    return json.dumps(frame).encode() + b"\n"


def _send(frame: dict[str, object] | bytes) -> None:
    """Write in one call: lines sent together (below the pipe's atomic size) reach the service together."""
    data = frame if isinstance(frame, bytes) else _line(frame)
    while data:
        data = data[os.write(1, data) :]


def _forever() -> None:
    while True:
        time.sleep(60)


def _child(kind: object) -> None:
    """Start the plan's child in this process group and return once it holds its lock."""
    if os.fork() == 0:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        if kind == "closes_pipes":
            for fd in (0, 1):
                os.close(fd)
        lock = os.open("rogue-child.lock", os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(lock, fcntl.LOCK_EX)
        Path("rogue-child.part").write_text(json.dumps({"pid": os.getpid(), "pgid": os.getpgid(0)}))
        os.rename("rogue-child.part", "rogue-child.json")
        time.sleep(CHILD_LIFETIME)
        os._exit(0)
    while not Path("rogue-child.json").exists():
        time.sleep(0.005)


def _hello() -> None:
    behaviour = PLAN.get("hello", "ok")
    if isinstance(behaviour, int):
        os._exit(behaviour)
    if isinstance(behaviour, dict):
        _send(bytes.fromhex(str(behaviour["raw"])))
        _forever()
    if behaviour == "silent":
        _forever()
    pid, pgid = os.getpid(), os.getpgid(0)
    hello: dict[str, object] = {"v": 1, "event": "hello", "pid": pid, "pgid": pgid, "python": "3.14.9"}
    if behaviour == "wrong_pid":
        hello["pid"] = os.getppid()
    elif behaviour == "wrong_pgid":
        hello["pgid"] = os.getpgid(os.getppid())
    line = _line(hello)
    _send({"noise_first": b"not a frame\n" + line, "twice": line + line}.get(str(behaviour), line))


def _ready(grant: str) -> None:
    ready = {
        "event": "ready",
        "grant": GRANT_ELSEWHERE if PLAN.get("ready") == "wrong_grant" else grant,
        "executable": sys.executable,
        "source_sha256": "0" * 64,
        "packages": {"rogue": "0"},
        "cuda": None,
        "device": "none",
    }
    _send(ready)


def _answer(behaviour: object, request: dict[str, object]) -> None:
    ok = {"id": request["id"], "ok": True, "seconds": 0.0, "facts": {}}
    if isinstance(behaviour, int):
        os._exit(behaviour)
    if isinstance(behaviour, dict):
        _send(bytes.fromhex(str(behaviour["raw"])))
        _forever()
    if behaviour == "silent":
        _forever()
    if behaviour == "cut":
        _send(json.dumps(ok).encode()[:10])
        os._exit(3)
    if behaviour == "huge":
        _send(b"x" * (1024 * 1024 + 10))
        _forever()
    if behaviour == "close_stdout":
        os.close(1)
        _forever()
    if behaviour == "fatal_event":
        _send({"event": "fatal", "code": "bad_frame", "message": "rogue says bad frame"})
        os._exit(3)
    if behaviour in ("fatal_stay", "fatal_exit"):
        _send({"id": request["id"], "ok": False, "code": "cuda_fatal", "message": "rogue hit the GPU"})
        if behaviour == "fatal_exit":
            os._exit(5)
        return
    if behaviour == "wrong_id":
        ok["id"] = int(str(request["id"])) + 1
    line = _line(ok)
    _send({"noise_first": b"engine noise on the frames\n" + line, "twice": line + line}.get(str(behaviour), line))
    if behaviour == "stray_later":
        time.sleep(0.1)
        _send(b"a stray line while nothing was asked\n")
        Path("rogue-stray.done").write_text("")
    if behaviour == "ok_then_exit":
        time.sleep(0.05)
        os._exit(0)


def main() -> None:
    if PLAN.get("ignore_term"):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    start = {"pid": os.getpid(), "pgid": os.getpgid(0), "ppid": os.getppid(), "fds": _descriptors()}
    Path("rogue-start.json").write_text(json.dumps({**start, "environ": dict(os.environ)}))
    if "child" in PLAN:
        _child(PLAN["child"])
    _hello()
    opening = sys.stdin.buffer.readline()
    if not opening:
        os._exit(0)
    _ready(json.loads(opening)["grant"])
    replies = PLAN.get("replies", [])
    behaviours = list(replies) if isinstance(replies, list) else []
    while line := sys.stdin.buffer.readline():
        with open("rogue-requests.log", "ab") as log:
            log.write(line)
        _answer(behaviours.pop(0) if behaviours else "ok", json.loads(line))
    os._exit(0)


if __name__ == "__main__":
    main()
