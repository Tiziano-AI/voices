"""Ephemeral acceptance server for the bundled voices studio."""

import argparse
import errno
import shutil
import sys
import time
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

import uvicorn

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT / "tests") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "tests"))

from fakes.engine import FakeEngine  # noqa: E402
from helpers import LONG_MOCK_AUDIO, seed_clone_voice, seed_voice  # noqa: E402
from studio_app import decoder  # noqa: E402

from voices.domain.engine_contracts import EngineAudio  # noqa: E402
from voices.edge.app import create_edge_app, resolve_web_dist  # noqa: E402
from voices.jobs.store import JobStore  # noqa: E402

# How long the "slow" fixture's engine takes per call, so a browser test can watch jobs wait and cancel them.
SLOW_DESIGN_SECONDS = 1.0
SLOW_SPEECH_SECONDS = 1.2


class _FillingDisk:
    """A disk that fills up as the engine starts its first call: from then on no job can record its progress.

    New jobs are still accepted here, so the page shows them waiting on the paused queue too.
    """

    def __init__(self, engine: FakeEngine) -> None:
        self.full = False
        self._engine = engine

    def speak(self, **_arguments: object) -> EngineAudio:
        self.full = True
        time.sleep(SLOW_SPEECH_SECONDS)
        return self._engine.audio()

    def refusing(self, write: Callable[..., None]) -> Callable[..., None]:
        def refuse(store: JobStore, *arguments: object) -> None:
            if self.full:
                raise OSError(errno.ENOSPC, "No space left on device")
            write(store, *arguments)

        return refuse


def build_app(fixture: str, engine: FakeEngine):
    fixture_root = REPO_ROOT / ".tmp" / "ui-fixture" / fixture
    shutil.rmtree(fixture_root, ignore_errors=True)
    library = fixture_root / "voices"
    out_dir = fixture_root / "outputs"
    library.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)

    if fixture == "many":
        for index in range(44):
            seed_voice(library, f"batch_voice_{index:02d}")
    elif fixture in {"seeded", "slow", "stalled"}:
        seed_voice(library, "noir_narrator")
        seed_voice(library, "radio_spark")
        seed_clone_voice(library, "matteo")

    return create_edge_app(
        library=library, out_dir=out_dir, engine=engine, job_root=fixture_root / "jobs", web_dist=resolve_web_dist()
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--fixture", choices=["empty", "seeded", "slow", "many", "stalled"], required=True)
    args = parser.parse_args()

    engine = FakeEngine()

    def slow(seconds: float):
        def call(**_arguments: object):
            time.sleep(seconds)
            return engine.audio()

        return call

    if args.fixture == "slow":
        engine.handlers["design"] = slow(SLOW_DESIGN_SECONDS)
        engine.handlers["speak"] = slow(SLOW_SPEECH_SECONDS)

    with ExitStack() as patches:
        patches.enter_context(patch("voices.workflow.clone_voice.normalize_upload_audio", side_effect=decoder()))
        patches.enter_context(
            patch("voices.workflow.clone_voice.convert_to_reference_audio", return_value=LONG_MOCK_AUDIO)
        )
        if args.fixture == "stalled":
            disk = _FillingDisk(engine)
            engine.handlers["speak"] = disk.speak
            patches.enter_context(patch.object(JobStore, "save", disk.refusing(JobStore.save)))
            patches.enter_context(patch.object(JobStore, "probe", disk.refusing(JobStore.probe)))
        app = build_app(args.fixture, engine)
        uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning", proxy_headers=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
