"""Each home's pinned checkpoints on disk: where each snapshot is, whether it is whole, and completing the rest.

A home reads its checkpoints, at the full commits its catalogue (:mod:`voices.catalog`) pins, from one Hugging Face
hub folder: the Mac from the shared Hugging Face cache, the DGX Spark by path and offline from DGX's hub,
``~/.local/share/dgx/models/hub``. When the Hugging Face client begins fetching a revision it records in
``models--<org>--<name>/trees/<revision>.json`` every file that revision has and its size. A checkpoint is whole
(``complete``) when ``snapshots/<revision>/`` there holds each of those files at that size, ``incomplete`` when it
lacks some, ``unrecorded`` when the snapshot is there but no usable record says what it should hold, and
``missing`` when there is no snapshot. Voices reads that record in one read and never writes one.

:func:`complete_snapshots` runs the client again, at exactly the pinned commit and never a branch such as ``main``,
for each checkpoint that is not whole: it records the revision if it is not recorded and fetches only the files the
snapshot lacks, keeping every file already there; nothing else in the hub is touched. It is what
``voices model fetch --download`` runs, the one command by which Voices fetches checkpoints on purpose. On the Spark
that folder is DGX's, so it is never created there. ``docs/spark-engine.md`` owns this.
"""

import errno
import json
import os
import re
import stat
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal, cast

import huggingface_hub.constants

from voices.catalog import Catalogue
from voices.domain.engine_contracts import ROLES, ModelPin, Role
from voices.domain.errors import InvalidInputError, ModelFetchError
from voices.home import Home

SPARK_HUB: Final = Path("~/.local/share/dgx/models/hub")
NAMED: Final = 3  # Files named in words; the JSON names every one.
_TREE_FORMAT_VERSION: Final = 1
_XET_HASH: Final = re.compile(r"[0-9a-f]{64}")
_MAX_NAME_BYTES: Final = 255
_MAX_PATH_BYTES: Final = 4096

# Fetch one checkpoint at one full commit into a hub folder; return the snapshot folder it landed in.
Download = Callable[[str, str, Path], Path]
State = Literal["complete", "incomplete", "unrecorded", "missing"]


@dataclass(frozen=True, slots=True)
class Checkpoint:
    """One pinned checkpoint, where its snapshot is in the hub, and how much of it is there. ``recorded`` is the
    number of files the hub records for the revision and ``missing_files`` those the snapshot does not hold whole
    (absent, a link to nothing, or not the recorded size); both are None unless the snapshot is there and recorded.
    """

    role: Role
    model_id: str
    revision: str
    snapshot: Path
    state: State
    recorded: int | None = None
    missing_files: tuple[str, ...] | None = None

    @property
    def present(self) -> bool:
        """Whether the snapshot is whole, so the engine can load it."""
        return self.state == "complete"

    def short(self) -> str:
        """The state in a few words, for a list of checkpoints."""
        match self.state:
            case "complete":
                return "complete"
            case "incomplete":
                return f"incomplete: lacks {len(self.missing_files or ())} of {self.recorded} files"
            case "unrecorded":
                return "not recorded: cannot be checked"
            case "missing":
                return "missing"

    def lacking(self) -> str:
        """Which recorded files an incomplete snapshot lacks, as words: ``2 of the 3 files ... (a, b)``."""
        names = self.missing_files or ()
        shown = ", ".join(names[:NAMED]) + (f" and {len(names) - NAMED} more" if len(names) > NAMED else "")
        return f"{len(names)} of the {self.recorded} files the hub records for that revision ({shown})"

    def refusal(self, words: str, hub: Path) -> str:
        """Why the engine cannot load this checkpoint, and the command that fixes it; ``words`` names its role."""
        named = f"The {words} checkpoint {self.model_id} at revision {self.revision}"
        match self.state:
            case "incomplete":
                return (f"{named} is incomplete in {hub}: {self.snapshot} lacks {self.lacking()}. `voices model fetch "
                        "--download` completes it in place.")  # fmt: skip
            case "unrecorded":
                return (f"{named} cannot be checked in {hub}: {self.snapshot} is there, but the hub holds no usable "
                        "record of the files that revision has. `voices model fetch --download` records it and fetches "
                        "what it lacks.")  # fmt: skip
            case _:
                return (f"{named} is not in {hub}: there is no {self.snapshot}. `voices model fetch --download` "
                        "fetches it.")  # fmt: skip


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
    """Each role's pinned checkpoint and how much of its snapshot is in ``hub``. Reads only, and offline."""
    return tuple(find_checkpoint(role, catalogue.pins[role], hub) for role in ROLES)


def find_checkpoint(role: Role, pin: ModelPin, hub: Path) -> Checkpoint:
    snapshot = snapshot_folder(hub, pin)
    try:
        info = os.stat(snapshot)
    except FileNotFoundError:
        return Checkpoint(role, pin.model_id, pin.revision, snapshot, "missing")
    except OSError as error:
        if error.errno in (errno.ENOTDIR, errno.ELOOP):
            return Checkpoint(role, pin.model_id, pin.revision, snapshot, "missing")
        raise
    if not stat.S_ISDIR(info.st_mode):
        return Checkpoint(role, pin.model_id, pin.revision, snapshot, "missing")
    recorded = _recorded(hub, pin)
    if recorded is None:
        return Checkpoint(role, pin.model_id, pin.revision, snapshot, "unrecorded")
    lacks: list[str] = []
    for name, size in sorted(recorded.items()):
        try:
            whole = _whole(snapshot / name, size)
        except OSError as error:
            if error.errno == errno.ENAMETOOLONG:
                return Checkpoint(role, pin.model_id, pin.revision, snapshot, "unrecorded")
            raise
        if not whole:
            lacks.append(name)
    state: State = "incomplete" if lacks else "complete"
    return Checkpoint(role, pin.model_id, pin.revision, snapshot, state, len(recorded), tuple(lacks))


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
                "state": pin.state,
                "missing_files": None if pin.missing_files is None else list(pin.missing_files),
            }  # fmt: skip
            for pin in checkpoints
        },
    }


def complete_snapshots(
    catalogue: Catalogue, hub: Path, download: Download, *, create_hub: bool, say: Callable[[Checkpoint], None]
) -> tuple[tuple[Checkpoint, ...], tuple[Role, ...]]:
    """Fetch, at exactly its pin and into ``hub``, what each checkpoint that is not whole lacks; a whole snapshot is
    not touched. ``create_hub`` is False where the folder is another owner's: then a missing one is refused. Return
    every checkpoint as found afterwards, and the roles fetched. ``say`` hears each one before it is fetched."""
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
        doing = f"Fetching {checkpoint.model_id} at {checkpoint.revision}"
        landed = download(checkpoint.model_id, checkpoint.revision, hub)
        if landed.absolute() != checkpoint.snapshot.absolute():
            raise ModelFetchError(f"{doing} ended in {landed}, not in its pinned snapshot {checkpoint.snapshot}.")
        after = find_checkpoint(checkpoint.role, catalogue.pins[checkpoint.role], hub)
        if not after.present:
            raise ModelFetchError(f"{doing} ended with {after.snapshot} {_still(after)}.")
        fetched.append(checkpoint.role)
    return find_checkpoints(catalogue, hub), tuple(fetched)


def downloads_disabled() -> bool:
    """Whether ``HF_HUB_OFFLINE`` is set for this process, which keeps the Hugging Face client off the network."""
    return bool(huggingface_hub.constants.HF_HUB_OFFLINE)


def _recorded(hub: Path, pin: ModelPin) -> dict[str, int] | None:
    """Each file the hub recorded for the pinned revision and its size, from one authoritative read of
    ``trees/<revision>.json``; None when absent or unusable (empty, wrong format, invalid path/size/xet hash).
    Transient I/O failures propagate so startup can retry."""
    tree_path = snapshot_folder(hub, pin).parents[1] / "trees" / f"{pin.revision}.json"
    try:
        raw = tree_path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as error:
        if error.errno in (errno.ENOTDIR, errno.ELOOP, errno.EISDIR):
            return None
        raise
    return _parse_tree_cache(raw)


def _parse_tree_cache(raw: bytes) -> dict[str, int] | None:
    try:
        parsed: object = json.loads(raw.decode("utf-8"))
    except UnicodeDecodeError, ValueError, RecursionError:
        return None
    if not isinstance(parsed, dict):
        return None
    doc = cast(dict[str, object], parsed)
    if type(doc.get("format_version")) is not int or doc["format_version"] != _TREE_FORMAT_VERSION:
        return None
    files = doc.get("files")
    if not isinstance(files, dict):
        return None
    recorded: dict[str, int] = {}
    for path, info in cast(dict[object, object], files).items():
        if not isinstance(path, str) or "\0" in path or any(part in ("", ".", "..") for part in path.split("/")):
            return None
        try:
            encoded = path.encode("utf-8")
        except UnicodeEncodeError:
            return None
        if len(encoded) > _MAX_PATH_BYTES or any(
            len(part.encode("utf-8")) > _MAX_NAME_BYTES for part in path.split("/")
        ):
            return None
        if not isinstance(info, dict):
            return None
        entry = cast(dict[str, object], info)
        size, blob_id, xet_hash = entry.get("size"), entry.get("blob_id"), entry.get("xet_hash")
        if type(size) is not int or size < 0 or not isinstance(blob_id, str):
            return None
        if xet_hash is not None and (not isinstance(xet_hash, str) or _XET_HASH.fullmatch(xet_hash) is None):
            return None
        recorded[path] = size
    return recorded or None


def _whole(path: Path, size: int) -> bool:
    """Whether the snapshot's entry leads, through its link, to a regular file of the recorded size."""
    try:
        info = os.stat(path)
    except FileNotFoundError:
        return False
    except OSError as error:
        if error.errno in (errno.ENOTDIR, errno.ELOOP):
            return False
        raise
    return stat.S_ISREG(info.st_mode) and info.st_size == size


def _still(after: Checkpoint) -> str:
    match after.state:
        case "incomplete":
            names = after.missing_files or ()
            there = [name for name in names if os.path.lexists(after.snapshot / name)]
            kept = (f"; {', '.join(there)} {'is' if len(there) == 1 else 'are'} there but not the size the hub records,"
                    " and the client does not fetch again a file the snapshot holds") if there else ""  # fmt: skip
            return f"still lacking {after.lacking()}{kept}"
        case "unrecorded":
            return "there, but the hub still holds no usable record of the files that revision has"
        case _:
            return "still not there"
