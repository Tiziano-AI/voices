"""Where the DGX Spark home keeps everything, and what must be on the machine before its service starts.

The library is ``~/.voices`` (or ``VOICES_LIBRARY``), the outputs ``~/.local/share/voices/outputs``, and the
service's state ``~/.local/state/voices/spark``: its lock, its grant record, its jobs and its worker's folder. The
speech engine's environment the worker runs in is Voices' own; the checkpoints it loads by path are DGX's, the
pinned snapshots in DGX's Hugging Face hub, read offline. :func:`check` says what is missing; the service refuses to
start without it, and doctor reports it. ``docs/spark-service.md`` owns this.
"""

import os
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from voices.catalog import SPARK
from voices.config import get_library_path
from voices.domain.engine_contracts import ROLES, Role
from voices.spark import grant
from voices.spark.handover import NOTICE
from voices.spark.lane_setup import ROLE_WORDS, snapshot_folder
from voices.spark.slot_cli import PYTHON, SERVE_PY
from voices.spark.worker_process import ENGINES, MAIN
from voices.studio_bundle import studio_bundle_path

PORT: Final = 8765
OUTPUTS: Final = Path("~/.local/share/voices/outputs")
ENGINE: Final = Path("~/.local/share/voices/engines/f-5151")  # The speech engine's environment.
HUB: Final = Path("~/.local/share/dgx/models/hub")


@dataclass(frozen=True, slots=True)
class SparkPlaces:
    """Every path the service uses. ``slot_python`` runs DGX's ``serve_py``; ``worker_main`` and ``worker_engines``
    are the worker's two files in this Voices install; ``web_dist`` is the Studio's bundled pages."""

    library: Path
    outputs: Path
    state: Path
    engine: Path
    hub: Path
    serve_py: Path
    slot_python: Path
    notice: Path
    worker_main: Path
    worker_engines: Path
    web_dist: Path
    port: int = PORT

    @classmethod
    def default(cls) -> "SparkPlaces":
        """This user's places on a DGX Spark."""
        return cls(
            library=get_library_path(),
            outputs=OUTPUTS.expanduser(),
            state=grant.STATE_ROOT.expanduser(),
            engine=ENGINE.expanduser(),
            hub=HUB.expanduser(),
            serve_py=SERVE_PY.expanduser(),
            slot_python=PYTHON,
            notice=NOTICE.expanduser(),
            worker_main=MAIN,
            worker_engines=ENGINES,
            web_dist=studio_bundle_path(),
        )

    @property
    def python(self) -> Path:
        """The engine environment's interpreter, which runs the worker."""
        return self.engine / "bin" / "python"

    @property
    def jobs(self) -> Path:
        return self.state / grant.SPARK / "jobs"

    @property
    def worker_root(self) -> Path:
        return self.state / grant.SPARK / "worker"


@dataclass(frozen=True, slots=True)
class Checkpoint:
    """One pinned checkpoint and whether its snapshot is in the hub, holding its ``config.json``."""

    role: Role
    model_id: str
    revision: str
    snapshot: Path
    present: bool


@dataclass(frozen=True, slots=True)
class Readiness:
    """What the service needs on this machine, as found; :meth:`refusals` says, in words, what is missing."""

    places: SparkPlaces
    ffmpeg: str | None
    engine: bool
    worker_files: tuple[tuple[Path, bool], ...]
    checkpoints: tuple[Checkpoint, ...]
    studio_bundle: bool

    def refusals(self) -> list[str]:
        places, missing = self.places, list[str]()
        if self.ffmpeg is None:
            missing.append("FFmpeg is not on this service's PATH (DGX installs it as /usr/bin/ffmpeg).")
        if not self.engine:
            missing.append(f"The speech engine's environment is not installed: {places.python} is not there.")
        for path, present in self.worker_files:
            if not present:
                missing.append(f"This Voices install lacks the worker's file {path}; reinstall Voices.")
        for pin in self.checkpoints:
            if not pin.present:
                missing.append(
                    f"The {ROLE_WORDS[pin.role]} checkpoint {pin.model_id} at revision {pin.revision} is not in "
                    f"{places.hub}: {pin.snapshot} holds no config.json."
                )
        if not self.studio_bundle:
            missing.append(f"This Voices install lacks the Studio's pages ({places.web_dist}); reinstall Voices.")
        return missing


def check(places: SparkPlaces, which: Callable[[str], str | None] = shutil.which) -> Readiness:
    """Look for FFmpeg (as Voices runs it, by name on ``PATH``), the engine's interpreter, the worker's files, each
    pinned snapshot and the Studio's pages. Reads only; starts nothing and asks the GPU host nothing."""
    python = places.python
    checkpoints: list[Checkpoint] = []
    for role in ROLES:
        pin = SPARK.pins[role]
        snapshot = snapshot_folder(places.hub, pin)
        checkpoints.append(Checkpoint(role, pin.model_id, pin.revision, snapshot, (snapshot / "config.json").is_file()))
    return Readiness(
        places=places,
        ffmpeg=which("ffmpeg"),
        engine=python.is_file() and os.access(python, os.X_OK),
        worker_files=tuple((path, path.is_file()) for path in (places.worker_main, places.worker_engines)),
        checkpoints=tuple(checkpoints),
        studio_bundle=(places.web_dist / "index.html").is_file(),
    )
