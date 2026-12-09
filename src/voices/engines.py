"""The engine a Voices process runs in itself, which only the Mac home has."""

from voices.adapter.mlx_engine import MlxEngine
from voices.catalog import catalogue
from voices.domain.engine_contracts import Engine
from voices.domain.errors import MissingDependencyError
from voices.home import current_home


def home_engine() -> Engine:
    """Return this process's engine: MLX on the Mac. A DGX Spark's models run only in its service's worker."""
    home = current_home()
    if home == "mac":
        return MlxEngine(catalogue(home))
    raise MissingDependencyError(
        "This DGX Spark has no in-process speech engine: its models run only in the Voices service's worker."
    )
