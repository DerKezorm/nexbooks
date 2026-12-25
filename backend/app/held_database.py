"""One connection to an SQLite database in WAL mode that stays open while the server runs.

For an app whose engine keeps no pool (``NullPool``): there the last connection to close removes the write-ahead log,
and the next writer makes it anew. SQLite then waits for the disk while it holds the write lock, and on a disk that
hangs every other writer, requests and background jobs alike, gives up with "database is locked". With one idle
connection open the log stays for all of them, also for other processes on the same file.

* ``HeldDatabase(engine, path)``: ``open()`` at the start, before the schema is brought up to date; ``close()`` when
  the server stops.
* ``swapped()`` around putting another file in the database's place (a restore). With a connection held the log is
  nearly always there, and a process that was killed left what it wrote last only in it. So the log moves aside and
  comes back together with its database; deleting it first would lose that when the restore fails.
* ``released()`` only closes and opens again, for an app that swaps the file in a way of its own.

What stays: once the log was taken over completely (a checkpoint, about every 4 MB written), the next writer begins it
anew and waits for the disk once, with the lock. The checkpoint itself holds no lock.

This file knows nothing of the app: it needs SQLAlchemy and the standard library only.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from sqlalchemy import Engine
from sqlalchemy.exc import SQLAlchemyError

logger = logging.getLogger(__name__)

#: What SQLite keeps beside a database and what belongs to it; ``-shm`` is made anew from the log.
LOGS = ("-wal", "-journal")
SHARED = "-shm"


def beside(path: Path, suffix: str) -> Path:
    return path.with_name(path.name + suffix)


class HeldDatabase:
    """``engine`` sets up its connections itself (WAL, waits); ``path`` is the file it opens."""

    def __init__(self, engine: Engine, path: Path) -> None:
        self.engine = engine
        self.path = path
        self._raw: Any = None
        self._lock = threading.Lock()

    @property
    def is_open(self) -> bool:
        return self._raw is not None

    def open(self) -> bool:
        """Opens the connection and writes once through it: held open alone, the first writer would still make the
        log. Answers whether it is held. Without it the app works as before, only worse on a slow disk: a failure is
        logged, never raised."""
        with self._lock:
            if self._raw is not None:
                return True
            raw: Any = None
            try:
                raw = self.engine.raw_connection()
                cursor = raw.cursor()
                # The same number again changes nothing but makes the log. A PRAGMA is a transaction of its own, none
                # stays open.
                version = int(cursor.execute("PRAGMA user_version").fetchone()[0])
                cursor.execute(f"PRAGMA user_version={version}")
                cursor.close()
            except (sqlite3.Error, SQLAlchemyError) as exc:
                logger.warning("The database could not be held open: %s", exc.__class__.__name__)
                if raw is not None:
                    raw.close()
                return False
            self._raw = raw
            return True

    def close(self) -> None:
        """As the last connection it takes the log into the database and removes it."""
        with self._lock:
            raw, self._raw = self._raw, None
            if raw is not None:
                raw.close()

    @contextmanager
    def released(self) -> Iterator[None]:
        """Inside, nothing is held; afterwards the connection is held again if it was before, whatever happened. For an
        app that puts the other file in place itself (``os.replace`` of a finished one)."""
        held = self.is_open
        self.close()
        try:
            yield
        finally:
            if held:
                self.open()

    @contextmanager
    def swapped(self, path: Path | None = None) -> Iterator[None]:
        """Inside, nothing is held and the place of the database is empty: the caller puts the other file there and
        does what belongs to it. All or nothing: when that raises, whatever lies there goes and the database from
        before comes back with its log; else the one from before is deleted. Afterwards the connection is held again
        if it was before. ``path``: another place than the engine's."""
        with self.released(), _aside(path or self.path):
            yield


@contextmanager
def _aside(target: Path) -> Iterator[None]:
    name = f".replaced-{time.time_ns()}"
    moved: list[tuple[Path, Path]] = []

    def back() -> None:
        # The database last: until then a start finds none rather than one without its log.
        for place, aside in reversed(moved):
            os.replace(aside, place)

    try:
        beside(target, SHARED).unlink(missing_ok=True)
        for place in (target, *(beside(target, suffix) for suffix in LOGS)):
            if place.exists():
                aside = target.with_name(target.name + name + place.name[len(target.name):])
                os.replace(place, aside)
                moved.append((place, aside))
    except BaseException:
        back()
        raise
    try:
        yield
    except BaseException:
        for place in (target, beside(target, SHARED), *(beside(target, suffix) for suffix in LOGS)):
            place.unlink(missing_ok=True)
        back()
        raise
    for _place, aside in moved:
        aside.unlink(missing_ok=True)
