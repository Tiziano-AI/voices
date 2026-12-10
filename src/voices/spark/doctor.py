"""Doctor on the DGX Spark home: what the service needs on this machine, and how the service stands.

It reports the pinned checkpoints it finds by path in DGX's hub, the speech engine's environment, the worker's
files, FFmpeg, the Studio's pages, the service's unit and listener and whether a GPU grant is recorded, plus the
refusals that would stop ``voices serve`` now. It reads only: it asks the GPU host nothing, starts no worker and
imports no Torch.
"""

from voices.spark.lane_setup import ROLE_WORDS
from voices.spark.places import Readiness
from voices.spark.service_status import ServiceStatus


def spark_sections(readiness: Readiness, status: ServiceStatus) -> dict[str, object]:
    """The Spark home's doctor sections, beside the library and runtime every home reports."""
    places = readiness.places
    return {
        "outputs": {"path": str(places.outputs), "exists": places.outputs.exists()},
        "studio_bundle": {
            "path": str(places.web_dist),
            "index_html": str(places.web_dist / "index.html"),
            "ready": readiness.studio_bundle,
        },
        "ffmpeg": {"ready": readiness.ffmpeg is not None, "path": readiness.ffmpeg},
        "models": {
            "hub": str(places.hub),
            "checkpoints": {
                pin.role: {
                    "model_id": pin.model_id,
                    "revision": pin.revision,
                    "snapshot": str(pin.snapshot),
                    "present": pin.present,
                }
                for pin in readiness.checkpoints
            },
        },
        "engine": {
            "python": str(places.python),
            "present": readiness.engine,
            "worker_files": [{"path": str(path), "present": present} for path, present in readiness.worker_files],
        },
        "service": status.document(),
        "refusals": readiness.refusals(),
    }


def spark_rows(readiness: Readiness, status: ServiceStatus) -> list[tuple[str, str]]:
    """The same, as the human doctor's table rows."""
    places = readiness.places
    rows = [
        ("outputs", f"{places.outputs} ({'ready' if places.outputs.exists() else 'missing'})"),
        ("studio bundle", f"{places.web_dist} ({'ready' if readiness.studio_bundle else 'missing'})"),
        ("ffmpeg", readiness.ffmpeg or "missing; the service needs it"),
        ("engine", f"{places.python} ({'ready' if readiness.engine else 'missing'})"),
    ]
    for pin in readiness.checkpoints:
        rows.append((ROLE_WORDS[pin.role], f"{pin.snapshot} ({'ready' if pin.present else 'missing'})"))
    rows += [("" if number else "service", line) for number, line in enumerate(status.lines())]
    rows += [("refusal", refusal) for refusal in readiness.refusals()]
    return rows
