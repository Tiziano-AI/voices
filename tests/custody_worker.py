"""A stand-in speech-engine worker for the living lane's tests: protocol v1 on its stdin and stdout, and no engine.

The lane's launch runs it as ``python -I -B -S custody_worker.py <plan.json> <procs-fd> <cgroup>``, so it imports
only the standard library and loads the protocol by path, as the real worker does. The plan says how it answers the
``open``, each ``load`` and each call: ``ok``, ``hang`` (until killed), ``fatal`` or ``exit``; whether its calls from
the ``gate_from``-th on (the first by default) wait for the ``gate`` file to exist; and the ``log`` where it appends
each request it reads, with its pid, as one JSON line. A ``design`` call writes the worker's float WAV (2400 samples
at 24 kHz) into its call folder.
"""

import hashlib
import importlib.util
import json
import os
import sys
import time

RATE = 24_000
SAMPLES = 2_400


def main() -> None:
    with open(sys.argv[1]) as handle:
        plan = json.load(handle)
    os.close(int(sys.argv[2]))  # The test's spawner writes the kernel's records of where it is.
    spec = importlib.util.spec_from_file_location("protocol", plan["protocol"])
    assert spec is not None and spec.loader is not None
    protocol = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(protocol)
    pid = os.getpid()
    calls = 0

    def note(**fields: object) -> None:
        with open(plan["log"], "a") as log:
            log.write(json.dumps({"pid": pid, **fields}) + "\n")

    def say(frame: dict[str, object]) -> None:
        sys.stdout.buffer.write(protocol.encode(frame))
        sys.stdout.buffer.flush()

    note(event="started", cgroup=sys.argv[3])
    say({"v": 1, "event": "hello", "pid": pid, "pgid": os.getpgid(0), "python": "3.14.0"})
    while line := sys.stdin.buffer.readline():
        request = protocol.decode(line)
        op = request["op"]
        note(event="request", op=op, id=request.get("id"))
        how = plan.get(op if op in ("open", "load") else "call", "ok")
        gate = plan.get("gate")
        calls += op not in ("open", "load")
        if op not in ("open", "load") and gate is not None and calls >= plan.get("gate_from", 1):
            while not os.path.exists(gate):
                time.sleep(0.01)
        if how == "hang":
            time.sleep(600)
        if how == "exit":
            os._exit(1)
        if op == "open":
            if how == "fatal":
                say({"event": "fatal", "code": "engine_unavailable", "message": "No engine on this stand-in."})
                return
            ready = {"event": "ready", "grant": request["grant"], "executable": sys.executable, "cuda": None}
            say(ready | {"source_sha256": "0" * 64, "packages": {"fake-torch": "0.0"}, "device": "fake device"})
            continue
        answer: dict[str, object] = {"id": request["id"]}
        if how == "fatal":
            say(answer | {"ok": False, "code": "cuda_fatal", "message": "The stand-in's CUDA context died."})
            return
        say(answer | {"ok": True, **result(protocol, request), "seconds": 0.01, "facts": {"fake": True}})


def result(protocol: object, request: dict[str, object]) -> dict[str, object]:
    op = request["op"]
    if op == "load":
        return {}
    if op == "recognize":
        return {"transcript": "Hello there.", "audio_sha256": request["audio_sha256"]}
    data = protocol.float_wav_header(SAMPLES, RATE) + b"\x00\x00\x80\x3d" * SAMPLES  # type: ignore[attr-defined]
    fd = os.open(os.path.join("calls", str(request["call"]), "out.wav"), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as out:
        out.write(data)
    digest = hashlib.sha256(data).hexdigest()
    return {"audio": "out.wav", "sha256": digest, "sample_rate": RATE, "samples": SAMPLES}


if __name__ == "__main__":
    main()
