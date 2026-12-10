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


# Each fixture's folder, which the acceptance runner names; it is emptied as the server starts.
FIXTURE_PARENT = REPO_ROOT / ".tmp" / "ui-fixture"
# A browser test frees a full disk by creating this file in the fixture's folder.
DISK_FREED = "disk-freed"
# The "faults" fixture keeps one job folder whose record cannot be read.
UNREADABLE_JOB_ID = "0123456789abcdef0123456789abcdef"


class _FillingDisk:
    """A disk that is full from the start, or fills up as the engine starts its first call, until a test frees it.

    While it is full no job can record its progress. In the "stalled" fixture new jobs are still accepted, so the
    page shows them waiting on the paused queue too; in "faults" every write is refused, new jobs included.
    """

    def __init__(self, engine: FakeEngine, root: Path, *, full: bool) -> None:
        self._filled = full
        self._engine = engine
        self._freed = root / DISK_FREED

    @property
    def full(self) -> bool:
        return self._filled and not self._freed.exists()

    def speak(self, **_arguments: object) -> EngineAudio:
        self._filled = True
        time.sleep(SLOW_SPEECH_SECONDS)
        return self._engine.audio()

    def refusing(self, write: Callable[..., None]) -> Callable[..., None]:
        def refuse(store: JobStore, *arguments: object) -> object:
            if self.full:
                raise OSError(errno.ENOSPC, "No space left on device")
            return write(store, *arguments)

        return refuse


def fresh_root(root: Path) -> Path:
    """Empty a fixture's folder, which must be a real folder directly inside the fixtures' own parent."""
    if not root.is_absolute() or root.is_symlink() or root.parent.resolve() != FIXTURE_PARENT.resolve():
        raise SystemExit(f"--root must be a folder directly inside {FIXTURE_PARENT}, not {root}.")
    if root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True)
    return root


def build_app(fixture: str, engine: FakeEngine, fixture_root: Path):
    library = fixture_root / "voices"
    out_dir = fixture_root / "outputs"
    library.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)

    if fixture == "many":
        for index in range(44):
            seed_voice(library, f"batch_voice_{index:02d}")
    elif fixture in {"seeded", "slow", "stalled", "faults"}:
        seed_voice(library, "noir_narrator")
        seed_voice(library, "radio_spark")
        seed_clone_voice(library, "matteo")
    if fixture == "faults":
        unreadable = fixture_root / "jobs" / UNREADABLE_JOB_ID
        unreadable.mkdir(parents=True)
        (unreadable / "job.json").write_bytes(b"{cut short by a full disk")

    return create_edge_app(
        library=library, out_dir=out_dir, engine=engine, job_root=fixture_root / "jobs", web_dist=resolve_web_dist()
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--fixture", choices=["empty", "seeded", "slow", "many", "stalled", "faults"], required=True)
    parser.add_argument("--root", type=Path, required=True, help=f"The fixture's folder in {FIXTURE_PARENT}.")
    args = parser.parse_args()
    fixture_root = fresh_root(args.root)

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
        # No browser can see what a drive flush changes, and a busy disk makes each one take up to a second:
        # skip it as `conftest.instant_flush` does. `test_publication_effects` runs the real one.
        patches.enter_context(patch("voices.store.durable._sync", lambda _fd: None))
        patches.enter_context(patch("voices.workflow.clone_voice.normalize_upload_audio", side_effect=decoder()))
        patches.enter_context(
            patch("voices.workflow.clone_voice.convert_to_reference_audio", return_value=LONG_MOCK_AUDIO)
        )
        if args.fixture in {"stalled", "faults"}:
            disk = _FillingDisk(engine, fixture_root, full=args.fixture == "faults")
            writes = ("save", "probe") if args.fixture == "stalled" else ("create", "save", "write_blob", "probe")
            if args.fixture == "stalled":
                engine.handlers["speak"] = disk.speak
            for name in writes:
                patches.enter_context(patch.object(JobStore, name, disk.refusing(getattr(JobStore, name))))
        app = build_app(args.fixture, engine, fixture_root)
        uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning", proxy_headers=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
