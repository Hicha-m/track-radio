"""Long SQL reads take turns instead of competing."""

from threading import Lock

from sqlalchemy.exc import TimeoutError as PoolTimeout


class OneAtATime:
    """SQLite's threads contend for its memory allocator: the same ranking took 6 ms of
    CPU alone and 46 ms among twelve, all of it wasted. In turn, every visitor is served
    sooner; one who would wait too long is refused as when the pool is full (503)."""

    def __init__(self, seconds=4):
        self.seconds, self.lock = seconds, Lock()

    def __enter__(self):
        if not self.lock.acquire(timeout=self.seconds):
            raise PoolTimeout("Trop de calculs en attente")

    def __exit__(self, *_error):
        self.lock.release()
