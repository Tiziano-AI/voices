"""Custody of the DGX Spark service's GPU grant: where a grant may be issued, how its worker is launched and ended,
and how a grant is proved free to release, by the living service or after its death. ``seam`` reads the kernel,
``systemd`` talks to the user manager, ``census`` proves a dead instance gone, ``grant_store`` keeps the record,
``launch`` owns one grant's worker and the live proof, ``settle`` the three settles. The worker's own first act,
placing and confining itself, is :mod:`voices.spark_worker.confine`. The living service's lane is ``lane``:
``custody`` holds its facts, ``bring_up`` and ``exchange`` are the job thread's, ``custodian`` ends, proves, releases
and removes, ``sentinel`` reads the notice, memory and the host's status, ``courtesy`` paces asks, ``worker_pipe``
starts the worker and speaks to it.
"""
