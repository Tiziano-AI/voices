"""Each home's pinned checkpoints on disk: where each snapshot is, whether it is there, and fetching the missing ones.

A home reads its checkpoints, at the full commits its catalogue (:mod:`voices.catalog`) pins, from one Hugging Face
hub folder: the Mac from the shared Hugging Face cache, the DGX Spark by path and offline from DGX's hub,
``~/.local/share/dgx/models/hub``. A checkpoint is present when ``models--<org>--<name>/snapshots/<revision>/`` there
holds its ``config.json``. :func:`fetch_missing` fetches each missing one at exactly its pinned commit into that same
folder, never a branch such as ``main``; it is what ``voices model fetch --download`` runs, the one command by which
Voices fetches checkpoints on purpose. On the Spark that folder is DGX's, so it is never created there.
``docs/spark-engine.md`` owns this.
"""

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Final

import huggingface_hub.constants

from voices.catalog import Catalogue
from voices.domain.engine_contracts import ROLES, ModelPin, Role
from voices.domain.errors import InvalidInputError, ModelFetchError
from voices.home import Home

SPARK_HUB: Final = Path("~/.local/share/dgx/models/hub")
CONFIG: Final = "config.json"

# Fetch one checkpoint at one full commit into a hub folder; return the snapshot folder it landed in.
Download = Callable[[str, str, Path], Path]


@dataclass(frozen=True, slots=True)
class Checkpoint:
    """One pinned checkpoint, where its snapshot is in the hub, and whether that holds its ``config.json``."""

    role: Role
    model_id: str
    revision: str
    snapshot: Path
    present: bool


def snapshot_folder(hub: Path, pin: ModelPin) -> Path:
    """Where the Hugging Face hub keeps a pinned checkpoint's snapshot; the Spark's worker loads it by this path."""
    return hub / f"models--{pin.model_id.replace('/', '--')}" / "snapshots" / pin.revision


def home_hub(home: Home) -> Path:
    """The hub folder a home reads its checkpoints from: the Mac's shared Hugging Face cache (``HF_HUB_CACHE``, as
    the Hugging Face client sets it), or DGX's hub on a Spark."""
    if home == "mac":
        return Path(huggingface_hub.constants.HF_HUB_CACHE).expanduser().absolute()
    return SPARK_HUB.expanduser()


def find_checkpoints(catalogue: Catalogue, hub: Path) -> tuple[Checkpoint, ...]:
    """Each role's pinned checkpoint and whether its snapshot is in ``hub``. Reads only."""
    found: list[Checkpoint] = []
    for role in ROLES:
        pin = catalogue.pins[role]
        snapshot = snapshot_folder(hub, pin)
        found.append(Checkpoint(role, pin.model_id, pin.revision, snapshot, (snapshot / CONFIG).is_file()))
    return tuple(found)


def checkpoints_document(hub: Path, checkpoints: tuple[Checkpoint, ...]) -> dict[str, object]:
    """The hub and each role's checkpoint, as doctor and ``voices model fetch`` report them."""
    return {
        "hub": str(hub),
        "checkpoints": {
            pin.role: {
                "model_id": pin.model_id,
                "revision": pin.revision,
                "snapshot": str(pin.snapshot),
                "present": pin.present,
            }  # fmt: skip
            for pin in checkpoints
        },
    }


def fetch_missing(
    catalogue: Catalogue, hub: Path, download: Download, *, create_hub: bool, say: Callable[[Checkpoint], None]
) -> tuple[tuple[Checkpoint, ...], tuple[Role, ...]]:
    """Fetch each checkpoint whose snapshot is not in ``hub``, at exactly its pin, into ``hub``; a snapshot already
    there is not touched. ``create_hub`` is False where the folder is another owner's: then a missing one is refused.
    Return every checkpoint as found afterwards, and the roles fetched. ``say`` hears each one before it is fetched.
    """
    if not create_hub and not hub.is_dir():
        raise InvalidInputError(
            f"The model hub {hub} is not on this machine. Voices fetches into it, never elsewhere, and does not create "
            "it: it is DGX's."
        )
    fetched: list[Role] = []
    for checkpoint in find_checkpoints(catalogue, hub):
        if checkpoint.present:
            continue
        say(checkpoint)
        landed = download(checkpoint.model_id, checkpoint.revision, hub)
        if landed.absolute() != checkpoint.snapshot.absolute() or not (landed / CONFIG).is_file():
            raise ModelFetchError(
                f"Fetching {checkpoint.model_id} at {checkpoint.revision} ended in {landed}, not in its pinned "
                f"snapshot {checkpoint.snapshot} with its {CONFIG}."
            )
        fetched.append(checkpoint.role)
    return find_checkpoints(catalogue, hub), tuple(fetched)


def downloads_disabled() -> bool:
    """Whether ``HF_HUB_OFFLINE`` is set for this process, which keeps the Hugging Face client off the network."""
    return bool(huggingface_hub.constants.HF_HUB_OFFLINE)
