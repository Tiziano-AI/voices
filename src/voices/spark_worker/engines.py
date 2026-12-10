"""The DGX Spark worker's speech engine, run by ``main.py`` only after ``open``.

This version has no engine: opening it refuses, so a worker started with it answers ``open`` with ``fatal``
``engine_unavailable`` and exits before touching Torch or CUDA, and no load or call ever reaches it. The Torch
calls replace this refusal in a later version; they implement ``protocol.Engine`` and may import Torch only inside
``open_engine`` and the methods it returns, never at module import.
"""


class EngineUnavailable(Exception):
    """This Voices version runs no speech engine on the DGX Spark."""


def open_engine() -> object:
    """Refuse: there is no engine to open yet."""
    raise EngineUnavailable("This Voices version has no DGX Spark speech engine; every call is refused.")
