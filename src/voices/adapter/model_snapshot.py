"""Immutable Hugging Face snapshot selection shared by every model adapter, and fetching one pinned snapshot."""

from pathlib import Path
from typing import Protocol, cast

import huggingface_hub

from voices.domain.errors import GenerationError, ModelFetchError
from voices.domain.revisions import require_model_revision


class _SnapshotHub(Protocol):
    """The typed public Hub overload used here, excluding unrelated optional APIs."""

    def snapshot_download(self, *, repo_id: str, revision: str, cache_dir: Path | None = None) -> str: ...


_hub = cast(_SnapshotHub, huggingface_hub)


def resolve_model_snapshot(model_id: str, revision: str) -> Path:
    """Resolve one exact commit in the standard shared HF cache, including offline mode.

    Passing the commit itself avoids resolving or publishing refs/main. The
    caller owns the process-global MLX lock across resolution, load and use.
    """
    revision = require_model_revision(revision)
    try:
        snapshot = Path(_hub.snapshot_download(repo_id=model_id, revision=revision)).resolve()
    except Exception as exc:
        raise GenerationError(f"Cannot resolve model '{model_id}' at revision '{revision}': {exc}") from exc
    if snapshot.name != revision or snapshot.parent.name != "snapshots" or not snapshot.is_dir():
        raise GenerationError(f"Model '{model_id}' did not resolve to the requested immutable snapshot '{revision}'.")
    return snapshot


def download_snapshot(model_id: str, revision: str, hub: Path) -> Path:
    """Fetch one checkpoint's files at exactly this full commit into the Hugging Face hub folder ``hub``.

    The commit itself is what is asked for, so the client writes no ref (``refs/main`` included); files already in
    the folder are kept. This reaches the network: only ``voices model fetch --download`` calls it."""
    revision = require_model_revision(revision)
    try:
        return Path(_hub.snapshot_download(repo_id=model_id, revision=revision, cache_dir=hub))
    except Exception as exc:
        raise ModelFetchError(f"Cannot fetch {model_id} at revision {revision} into {hub}: {exc}") from exc
