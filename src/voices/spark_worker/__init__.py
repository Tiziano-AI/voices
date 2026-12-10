"""The DGX Spark GPU worker: three files run by path on the engine environment's CPython 3.14, never imported there.

The service imports `protocol` from here to speak to it; nothing else in Voices imports `main` or `engines`.
"""
