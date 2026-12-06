"""Room for the app's short SQLite busy waits on a slow CI disk."""
from app.data_engine.storage import klines_repo


def patient_klines_waits(monkeypatch, seconds=5.0):
    """Short K-line connection waits outlast a loaded runner's lock.

    Revision reads and source prefix watches wait 0.1 s for a lock, bar delivery
    1 s. On a loaded Linux runner another connection of the same test can hold
    the file longer, and the app then gives up on that step by design: a
    forward-run preparation becomes FAILED with "database is locked", a live
    history bar asks its subscribers to resync. Tests whose subject is not that
    response wait as long as the app's other connections instead.
    """
    connect = klines_repo._connect

    def patient(*, timeout_seconds=30.0, **options):
        return connect(timeout_seconds=max(float(timeout_seconds), seconds), **options)

    monkeypatch.setattr(klines_repo, "_connect", patient)
