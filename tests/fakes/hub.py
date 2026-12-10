"""A Hugging Face hub folder for tests, laid out as `huggingface_hub` 2.x lays one out for one pinned revision.

`models--<org>--<name>/` holds each file's bytes under `blobs/`, the snapshot `snapshots/<revision>/` of links to them,
and `trees/<revision>.json`, the listing of every file of that revision the client records (format 1: each path's
`size` and `blob_id`, plus `lfs_sha256` and `lfs_size` for large files) before it fetches a file. These checkpoints
are three small files, not models: nothing here is real hub metadata, and no test sends it anywhere.
"""

import hashlib
import json
import os
from collections.abc import Iterable, Mapping
from pathlib import Path

from voices.checkpoints import snapshot_folder
from voices.domain.engine_contracts import ModelPin

FILES: Mapping[str, bytes] = {
    "config.json": b'{"model_type": "stand-in"}\n',
    "model-00001-of-00002.safetensors": b"first half of the weights " * 40,
    "model-00002-of-00002.safetensors": b"second half of the weights " * 40,
}


def repository(hub: Path, pin: ModelPin) -> Path:
    return hub / f"models--{pin.model_id.replace('/', '--')}"


def record(hub: Path, pin: ModelPin, files: Mapping[str, bytes] = FILES) -> Path:
    """Write the listing the client records for the pinned revision; return its path."""
    entries: dict[str, dict[str, object]] = {}
    for name, content in sorted(files.items()):
        entry: dict[str, object] = {"size": len(content), "blob_id": _git_blob(content)}
        if name.endswith(".safetensors"):
            entry.update(lfs_sha256=hashlib.sha256(content).hexdigest(), lfs_size=len(content))
        entries[name] = entry
    listing = repository(hub, pin) / "trees" / f"{pin.revision}.json"
    listing.parent.mkdir(parents=True, exist_ok=True)
    listing.write_text(json.dumps({"format_version": 1, "files": entries}, indent=1))
    return listing


def place(hub: Path, pin: ModelPin, names: Iterable[str] | None = None, files: Mapping[str, bytes] = FILES) -> Path:
    """Put files of the pinned snapshot in place as the client does: the blob, then the snapshot's link to it."""
    snapshot = snapshot_folder(hub, pin)
    snapshot.mkdir(parents=True, exist_ok=True)
    for name in files if names is None else names:
        blob = repository(hub, pin) / "blobs" / hashlib.sha256(files[name]).hexdigest()
        blob.parent.mkdir(parents=True, exist_ok=True)
        blob.write_bytes(files[name])
        (snapshot / name).symlink_to(os.path.relpath(blob, snapshot))
    return snapshot


def whole(hub: Path, pin: ModelPin, files: Mapping[str, bytes] = FILES) -> Path:
    """A snapshot fetched to the end: the revision recorded and every file in place."""
    record(hub, pin, files)
    return place(hub, pin, files=files)


def tree(folder: Path) -> dict[str, tuple[int, int, str]]:
    """Every entry under ``folder``, links not followed: its inode, mtime and link target or size."""
    found: dict[str, tuple[int, int, str]] = {}
    for path in sorted(folder.rglob("*")):
        info = path.lstat()
        what = os.readlink(path) if path.is_symlink() else str(info.st_size)
        found[str(path.relative_to(folder))] = (info.st_ino, info.st_mtime_ns, what)
    return found


def _git_blob(content: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(content) + content, usedforsecurity=False).hexdigest()
