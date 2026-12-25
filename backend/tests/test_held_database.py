"""``held_database``: one connection stays open, and another file takes the database's place. Nothing of the app is
used here: the tests go with the file."""

from __future__ import annotations

import logging
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import Engine, create_engine, event, text
from sqlalchemy.pool import NullPool

from app.held_database import HeldDatabase, beside

PROGRAM = """import sqlite3, sys
connection = sqlite3.connect(sys.argv[1])
connection.execute("INSERT INTO notes VALUES ('program')")
connection.commit()
connection.close()"""


@pytest.fixture
def held(tmp_path: Path) -> Iterator[HeldDatabase]:
    path = tmp_path / "data" / "app.db"
    path.parent.mkdir()
    engine = create_engine(f"sqlite:///{path}", poolclass=NullPool, connect_args={"check_same_thread": False})

    @event.listens_for(engine, "connect")
    def _wal(connection: sqlite3.Connection, _record: object) -> None:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA synchronous=NORMAL")

    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE notes (word TEXT)"))
    write(engine, "before")
    database = HeldDatabase(engine, path)
    yield database
    database.close()


def write(engine: Engine, word: str) -> None:
    with engine.begin() as connection:
        connection.execute(text("INSERT INTO notes VALUES (:word)"), {"word": word})


def words(engine: Engine) -> list[str]:
    with engine.connect() as connection:
        return list(connection.execute(text("SELECT word FROM notes ORDER BY rowid")).scalars())


def backup(folder: Path) -> Path:
    """A database as a backup holds it: one file, no log."""
    path = folder / "backup.db"
    connection = sqlite3.connect(path)
    connection.execute("CREATE TABLE notes (word TEXT)")
    connection.execute("INSERT INTO notes VALUES ('restored')")
    connection.commit()
    connection.close()
    return path


def files(held: HeldDatabase) -> list[str]:
    return sorted(path.name for path in held.path.parent.iterdir())


# --- Open ----------------------------------------------------------------------------------------------------------


def test_without_it_every_writer_makes_the_log_anew(held: HeldDatabase) -> None:
    assert files(held) == ["app.db"]


def test_the_log_is_there_before_the_first_writer_and_stays_for_all(held: HeldDatabase) -> None:
    assert held.open() is True and held.is_open is True
    log = beside(held.path, "-wal")
    assert log.stat().st_size > 0, "written once through it, not only opened"
    before = log.stat().st_ino
    # A request, a job in the background, another program on the same file.
    write(held.engine, "request")
    job = threading.Thread(target=write, args=(held.engine, "job"))
    job.start()
    job.join()
    subprocess.run([sys.executable, "-c", PROGRAM, str(held.path)], check=True)
    assert log.stat().st_ino == before
    assert words(held.engine) == ["before", "request", "job", "program"]


def test_nothing_stays_locked_and_the_number_of_the_database_stays(held: HeldDatabase) -> None:
    with held.engine.connect() as connection:
        connection.exec_driver_sql("PRAGMA user_version=42")
    held.open()
    other = sqlite3.connect(held.path, timeout=0, isolation_level=None)
    other.execute("BEGIN IMMEDIATE")
    other.execute("ROLLBACK")
    # No old state is kept either: the log can be taken over whole.
    assert other.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
    assert other.execute("PRAGMA user_version").fetchone()[0] == 42
    other.close()


def test_opened_twice_closed_twice_and_opened_again(held: HeldDatabase) -> None:
    assert held.open() and held.open()
    write(held.engine, "in the log")
    held.close()
    held.close()
    assert held.is_open is False
    assert files(held) == ["app.db"], "taken into the database and removed"
    assert held.open() and words(held.engine) == ["before", "in the log"]


def test_a_failure_is_logged_and_the_app_goes_on(held: HeldDatabase, caplog: pytest.LogCaptureFixture) -> None:
    held.path.write_bytes(b"no database at all, only some bytes" * 100)
    with caplog.at_level(logging.WARNING):
        assert held.open() is False
    assert held.is_open is False and "could not be held open" in caplog.text


# --- Another file in its place -------------------------------------------------------------------------------------


def test_the_other_file_takes_the_place_and_is_held(held: HeldDatabase, tmp_path: Path) -> None:
    held.open()
    write(held.engine, "in the log")
    with held.swapped():
        assert held.is_open is False and not held.path.exists()
        assert not beside(held.path, "-wal").exists()
        shutil.copyfile(backup(tmp_path), held.path)
    assert held.is_open is True
    write(held.engine, "after")
    assert words(held.engine) == ["restored", "after"], "written into the new file, not into the one that is gone"
    assert files(held) == ["app.db", "app.db-shm", "app.db-wal"]


def test_when_that_fails_the_database_from_before_is_held_again(held: HeldDatabase, tmp_path: Path) -> None:
    held.open()
    with pytest.raises(RuntimeError), held.swapped():
        shutil.copyfile(backup(tmp_path), held.path)
        # The other file is in use already and has a log of its own.
        write(held.engine, "into the restored one")
        raise RuntimeError
    assert held.is_open is True
    write(held.engine, "after")
    assert words(held.engine) == ["before", "after"]
    assert files(held) == ["app.db", "app.db-shm", "app.db-wal"]


@pytest.mark.parametrize("fails", [True, False])
def test_an_app_that_swaps_the_file_itself(held: HeldDatabase, tmp_path: Path, fails: bool) -> None:
    held.open()
    write(held.engine, "in the log")
    try:
        with held.released():
            assert held.is_open is False and files(held) == ["app.db"], "the log is in the database"
            if fails:
                raise RuntimeError
            os.replace(backup(tmp_path), held.path)
    except RuntimeError:
        assert fails
    assert held.is_open is True
    assert words(held.engine) == (["before", "in the log"] if fails else ["restored"])


def killed(held: HeldDatabase, word: str) -> None:
    """``word`` stands only in the log, as after a process that was killed."""
    held.open()
    write(held.engine, word)
    copies = {suffix: held.path.parent.parent / f"copy{suffix}" for suffix in ("", "-wal")}
    for suffix, copy in copies.items():
        shutil.copyfile(beside(held.path, suffix), copy)
    held.close()
    for suffix, copy in copies.items():
        shutil.move(copy, beside(held.path, suffix))


@pytest.mark.parametrize("fails", [True, False])
def test_the_log_of_a_killed_process_stays_with_its_database(held: HeldDatabase, tmp_path: Path, fails: bool) -> None:
    killed(held, "only in the log")
    if fails:
        with pytest.raises(RuntimeError), held.swapped():
            shutil.copyfile(backup(tmp_path), held.path)
            raise RuntimeError
        assert words(held.engine) == ["before", "only in the log"]
    else:
        with held.swapped():
            shutil.copyfile(backup(tmp_path), held.path)
        assert words(held.engine) == ["restored"]
    assert held.is_open is False, "it was not held before"
    assert files(held) == ["app.db"]


def test_a_file_that_cannot_be_moved_changes_nothing(held: HeldDatabase, monkeypatch: pytest.MonkeyPatch) -> None:
    killed(held, "only in the log")
    real, calls = os.replace, []

    def second_fails(source: Path, target: Path) -> None:
        calls.append(source)
        if len(calls) == 2:
            raise PermissionError
        real(source, target)

    monkeypatch.setattr("app.held_database.os.replace", second_fails)
    with pytest.raises(PermissionError), held.swapped():
        pytest.fail("never reached")
    assert words(held.engine) == ["before", "only in the log"]


def test_no_database_before_and_none_after_a_failure(held: HeldDatabase, tmp_path: Path) -> None:
    empty = tmp_path / "new" / "app.db"
    empty.parent.mkdir()
    with pytest.raises(RuntimeError), held.swapped(empty):
        shutil.copyfile(backup(tmp_path), empty)
        raise RuntimeError
    assert list(empty.parent.iterdir()) == []
    assert words(held.engine) == ["before"], "the engine's own stays out of it"
