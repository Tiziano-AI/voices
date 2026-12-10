"""Fake speech engines for the DGX Spark worker: the real `main.py` runs this file in a child, with no Torch or CUDA.

Like the real engines module it imports only the standard library, never Voices, and stays valid Python 3.14. It
reads what to do from `fake-engine.json` in the worker's root (its working directory), when present, and appends
one JSON line per event to `fake-engine.log` there, so a test sees what reached the engine and in which order.
Its `imported` line also records the worker's process ids, umask, environment and open descriptors as it runs.
Every plan key is optional:

- `noisy`: print to stdout, through Python and straight to fd 1, at import, at open and in every call.
- `import_sleep`, `open_sleep`: seconds spent importing or opening, as Torch's import and CUDA start take time.
- `ignore_term`: once open, ignore SIGTERM, so whoever stops the worker must escalate to SIGKILL.
- `faults`: per operation (`load`, `design`, `clone`, `recognize`, `align`), one of `{"raise": code}` (an engine
  code such as `cuda_fatal` or `output_refused`, or `unexpected` for an exception without one), `{"exit": status}`
  (die mid-call without replying), `{"sleep": seconds}` (then answer), or `{"output": kind}` to answer with
  `nan_facts`, `huge_transcript`, `empty_samples`, `odd_samples`, `nan_samples`, `bad_rate` or `wrong_shape`.

Speech is a 0.1 s ramp at 24 kHz; a transcript names the sample count it heard; alignment spreads the supplied
words evenly over the audio. Clone reads the reference at the path it is given and reports that file's SHA-256.
"""

import hashlib
import json
import os
import signal
import struct
import sys
import time
from pathlib import Path

PLAN_FILE = "fake-engine.json"
LOG_FILE = "fake-engine.log"
SAMPLE_RATE = 24_000
SAMPLES = 2_400
_PLAN: dict[str, object] = json.loads(Path(PLAN_FILE).read_text()) if Path(PLAN_FILE).exists() else {}


def _log(event: str, **details: object) -> None:
    with open(LOG_FILE, "a", encoding="utf-8") as log:
        log.write(json.dumps({"event": event, **details}) + "\n")


def _noise(where: str) -> None:
    if _PLAN.get("noisy"):
        print(f"fake engine noise at {where}")
        sys.stdout.write(f"{{not a frame from {where}}}\n")
        os.write(1, f"fake engine fd 1 noise at {where}\n".encode())


def _descriptors() -> list[list[int]]:
    """Every descriptor open below 1024 as `[fd, device, inode]`: the worker's own and any it inherited."""
    found: list[list[int]] = []
    for fd in range(1024):
        try:
            info = os.fstat(fd)
        except OSError:
            continue
        found.append([fd, info.st_dev, info.st_ino])
    return found


_IMPORTED = sorted({name.partition(".")[0] for name in sys.modules})
# Where each module the interpreter does not list as standard library came from, when it has a file.
_ORIGINS = {
    name: getattr(sys.modules[name], "__file__", None) for name in _IMPORTED if name not in sys.stdlib_module_names
}
_UMASK = os.umask(0o077)
os.umask(_UMASK)
_PROCESS = {"pid": os.getpid(), "pgid": os.getpgid(0), "ppid": os.getppid(), "umask": _UMASK, "fds": _descriptors()}
_log("imported", modules=_IMPORTED, origins=_ORIGINS, environ=dict(os.environ), **_PROCESS)
_noise("import")
time.sleep(float(str(_PLAN.get("import_sleep", 0))))


class FakeRefusal(Exception):
    """An engine refusal carrying one of the protocol's engine codes."""

    def __init__(self, code: str) -> None:
        super().__init__(f"fake engine says {code}")
        self.code = code


def _fault(operation: str) -> str | None:
    """Apply the plan's fault for an operation; return the output kind it asks for, if any."""
    _noise(operation)
    faults = _PLAN.get("faults", {})
    fault = faults.get(operation, {}) if isinstance(faults, dict) else {}
    if "raise" in fault:
        if fault["raise"] == "unexpected":
            raise ValueError("fake engine failed without a code")
        raise FakeRefusal(str(fault["raise"]))
    if "exit" in fault:
        os._exit(int(fault["exit"]))
    time.sleep(float(fault.get("sleep", 0)))
    return fault.get("output")


def _speech(kind: str | None) -> tuple[object, object, dict[str, object]]:
    values = [float("nan")] * SAMPLES if kind == "nan_samples" else [i / SAMPLES for i in range(SAMPLES)]
    samples = struct.pack(f"<{SAMPLES}f", *values)
    if kind == "empty_samples":
        samples = b""
    elif kind == "odd_samples":
        samples = samples[:-1]
    facts: dict[str, object] = {"fake": True}
    if kind == "nan_facts":
        facts["nan"] = float("nan")
    elif kind == "wrong_shape":
        facts["fake"] = [1, 2]
    return samples, 0 if kind == "bad_rate" else SAMPLE_RATE, facts


class FakeEngine:
    """Answers every protocol call deterministically, after any fault its plan sets."""

    def identity(self) -> dict[str, object]:
        return {"packages": {"fake-torch": "0.0"}, "cuda": "fake", "device": "fake device"}

    def load(self, *, role: str, model_id: str, revision: str, snapshot: str, loop: str | None) -> dict[str, object]:
        _log("load", role=role, model_id=model_id, revision=revision, snapshot=snapshot, loop=loop)
        kind = _fault("load")
        return {"loop": loop, "nan": float("nan")} if kind == "nan_facts" else {"loop": loop}

    def design(self, *, text: str, instruct: str, language: str) -> tuple[object, object, dict[str, object]]:
        _log("design", text=text, instruct=instruct, language=language)
        return _speech(_fault("design"))

    def clone(self, *, text: str, language: str, ref: str, ref_text: str) -> tuple[object, object, dict[str, object]]:
        heard = hashlib.sha256(Path(ref).read_bytes()).hexdigest()
        _log("clone", text=text, language=language, ref=ref, ref_text=ref_text, ref_read_sha256=heard)
        samples, rate, facts = _speech(_fault("clone"))
        return samples, rate, {**facts, "ref_read_sha256": heard}

    def recognize(self, *, audio: bytes, language: str) -> tuple[str, dict[str, object]]:
        _log("recognize", samples=len(audio) // 4, language=language)
        kind = _fault("recognize")
        transcript = "x" * (2 * 1024 * 1024) if kind == "huge_transcript" else f"Fake words from {len(audio) // 4}."
        return transcript, {"new_tokens": 4}

    def align(
        self, *, audio: bytes, text: str, language: str
    ) -> tuple[list[tuple[str, float, float]], dict[str, object]]:
        _log("align", samples=len(audio) // 4, text=text, language=language)
        _fault("align")
        words = text.split()
        step = len(audio) / 4 / 16_000 / max(len(words), 1)
        return [(word, index * step, (index + 1) * step) for index, word in enumerate(words)], {}


def open_engine() -> FakeEngine:
    """Open the fake engine as the worker does after `open`."""
    _log("opened")
    _noise("open")
    time.sleep(float(str(_PLAN.get("open_sleep", 0))))
    if _PLAN.get("ignore_term"):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    return FakeEngine()
