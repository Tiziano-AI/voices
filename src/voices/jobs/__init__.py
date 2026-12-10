"""Engine work as jobs: one first-in, first-out queue per home, run one stage at a time and published once.

``model`` defines what a job records, ``store`` keeps those records, ``stages`` says what each kind of job captures
at submit, runs and publishes, ``lane`` is how a home with a shared accelerator reaches it, and ``runner`` drives
the queue, cancellation and recovery after a restart.
"""
