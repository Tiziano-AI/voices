"""Custody of the DGX Spark service's GPU grant: where a grant may be issued, how its worker is launched and ended,
and how a grant is proved free to release, by the living service or after its death. ``seam`` reads the kernel,
``systemd`` talks to the user manager, ``confine`` is the worker's first act, ``census`` proves a dead instance gone,
``grant_store`` keeps the record, ``launch`` owns one grant's worker and the live proof, ``settle`` the three settles.
"""
