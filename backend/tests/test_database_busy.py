"""A slow disk under the database: what only reads never fails or waits for a lock because of the note "last used", one
connection stays open while the server runs (the write-ahead log is not made anew by every writer), a new version's
steps and a restore get along with it."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, delete, func, select, text, update
from sqlalchemy.pool import NullPool

from app import db as database
from app.config import get_settings
from app.db import SessionLocal
from app.held_database import HeldDatabase
from app.main import app
from app.models import (
    AUTHOR,
    EREADER_OPDS,
    Account,
    ApiKey,
    AuthSession,
    Credit,
    Device,
    EreaderLink,
    Job,
    ListFetch,
    Setting,
    ShelfFetch,
    utcnow,
)
from app.services import backups, ereaders, jobs, people_info

from .app_helpers import device_token
from .browse_helpers import Browse
from .conftest import new_client
from .reading_helpers import World

#: Well below the wait of an ordinary write (``db.BUSY_SECONDS``), with room for a busy machine.
SOON = 5.0
RECORDS = Path(__file__).parent / "schema"


@contextmanager
def locked() -> Iterator[None]:
    """Another writer holds the write lock, as one that waits for the disk does."""
    other = sqlite3.connect(get_settings().database_path, isolation_level=None)
    try:
        other.execute("BEGIN IMMEDIATE")
        yield
    finally:
        other.execute("ROLLBACK")
        other.close()


def soon(client: TestClient, path: str, **headers: str) -> Any:
    start = time.perf_counter()
    answer = client.get(path, headers=headers)
    assert answer.status_code == 200, answer.text
    assert time.perf_counter() - start < SOON
    return answer


def value(column: Any) -> Any:
    with SessionLocal() as db:
        return db.scalar(select(column))


# --- "Last used" is only a note ------------------------------------------------------------------------------------


def test_a_key_reads_while_another_writer_holds_the_database(client: TestClient, operator: Account) -> None:
    assert client.put("/api/v1/settings", json={"api_keys_allowed": True}).status_code == 200
    made = client.post("/api/v1/api-keys", json={"name": "nexdeck"})
    assert made.status_code == 201, made.text
    bearer = f"Bearer {made.json()['secret']}"
    with new_client() as program:
        with locked():
            soon(program, "/api/v1/libraries", Authorization=bearer)
        assert value(ApiKey.last_used_at) is None
        # The next one notes it.
        soon(program, "/api/v1/libraries", Authorization=bearer)
        assert value(ApiKey.last_used_at) is not None


def test_the_app_reads_while_another_writer_holds_the_database(operator: Account) -> None:
    bearer = f"Bearer {device_token(operator)}"
    with SessionLocal() as db:
        db.execute(update(Device).values(last_used_at=None))
        db.commit()
    with new_client() as phone:
        with locked():
            soon(phone, "/api/v1/libraries", Authorization=bearer)
        assert value(Device.last_used_at) is None
        soon(phone, "/api/v1/libraries", Authorization=bearer)
        assert value(Device.last_used_at) is not None


def test_a_browser_reads_while_another_writer_holds_the_database(client: TestClient, operator: Account) -> None:
    before = utcnow() - timedelta(hours=1)
    with SessionLocal() as db:
        db.execute(update(AuthSession).values(last_seen_at=before, expires_at=before + timedelta(days=2)))
        db.commit()
    with locked():
        soon(client, "/api/v1/libraries")
    assert value(AuthSession.last_seen_at) == before
    soon(client, "/api/v1/libraries")
    assert value(AuthSession.last_seen_at) > before
    assert value(AuthSession.expires_at) > before + timedelta(days=3), "the session slides as ever"
    assert value(Account.last_seen_at) > before


def test_an_e_reader_reads_while_another_writer_holds_the_database(operator: Account) -> None:
    with SessionLocal() as db:
        secret = ereaders.make(db, db.get(Account, operator.id), "Reader", EREADER_OPDS)[1]
    with SessionLocal() as db, locked():
        start = time.perf_counter()
        caller = ereaders.authenticate(db, EREADER_OPDS, operator.name, secret)
        assert time.perf_counter() - start < SOON
        assert caller is not None and caller.account.name == operator.name
    assert value(EreaderLink.last_used_at) is None


# --- Looking at a page queues a look-up: that is a note as well -------------------------------------------------------


def queued(kind: str) -> int:
    with SessionLocal() as db:
        return db.scalar(select(func.count()).select_from(Job).where(Job.kind == kind, Job.state == "queued")) or 0


@pytest.mark.parametrize(("path", "kind"), [
    ("browse", "shelves"), ("shelves/krimi", "shelves"), ("lists/best", "lists"), ("browse/personal", "")])
def test_the_shelves_are_shown_while_another_writer_holds_the_database(monkeypatch: pytest.MonkeyPatch,
                                                                       path: str, kind: str) -> None:
    world = Browse(monkeypatch, fetch_shelves=False)
    with SessionLocal() as db:
        for table in (ShelfFetch, ListFetch, Job):
            db.execute(delete(table))
        db.commit()
    path = f"/api/v1/discover/{path}?market=de"
    with new_client(world.carol) as carol:
        with locked():
            soon(carol, path)
        assert queued(kind) == 0
        # The next look queues what is due (the page made for one person has nothing of its own to fetch).
        soon(carol, path)
        assert (queued(kind) > 0) is bool(kind)


def test_the_authors_are_shown_while_another_writer_holds_the_database(operator: Account,
                                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    world = World()
    monkeypatch.setattr(people_info, "enabled", lambda _db: True)
    with SessionLocal() as db:
        author = db.scalar(select(Credit.person_id).where(Credit.role == AUTHOR).order_by(Credit.person_id))
        db.execute(delete(Job))
        db.commit()
    with new_client(world.rita) as rita:
        for path in ("/api/v1/authors", f"/api/v1/people/{author}"):
            with locked():
                soon(rita, path)
            assert queued(people_info.KIND) == 0
            soon(rita, path)
            assert queued(people_info.KIND) > 0
            with SessionLocal() as db:
                db.execute(delete(Job))
                db.commit()


# --- The wait itself ----------------------------------------------------------------------------------------------


def test_a_note_waits_only_a_moment_and_a_real_write_as_long_as_before(operator: Account) -> None:
    def wait(db: Any) -> int:
        return db.execute(text("PRAGMA busy_timeout")).scalar()

    with SessionLocal() as db:
        seen: list[int] = []
        assert database.note(db, lambda: seen.append(wait(db))) is True
        assert seen == [database.NOTE_WAIT_MS]
        assert wait(db) == database.BUSY_SECONDS * 1000
        row = db.get(Account, operator.id)
        with locked():
            assert database.note(db, lambda: db.execute(update(Account).values(display_name="x"))) is False
        assert wait(db) == database.BUSY_SECONDS * 1000
        # What was read before is whole, also for a row that leaves the session now.
        db.expunge(row)
        assert row.name == operator.name and row.display_name != "x"


def test_a_note_that_fails_for_another_reason_is_no_busy_database(operator: Account) -> None:
    with SessionLocal() as db, pytest.raises(Exception, match="no such table"):
        database.note(db, lambda: db.execute(text("UPDATE nothing_here SET x = 1")))


# --- One connection stays open (``test_held_database.py`` has the rest) --------------------------------------------


def wal() -> Path:
    path = get_settings().database_path
    return path.with_name(path.name + "-wal")


def test_the_log_stays_for_requests_and_jobs_while_the_server_runs_and_goes_when_it_stops() -> None:
    with TestClient(app):
        assert database.held.is_open is True
        inode = wal().stat().st_ino
        with SessionLocal() as db:
            db.merge(Setting(key="probe", value="x"))
            jobs.enqueue(db, "a kind nobody knows")
            db.commit()
        with SessionLocal() as db:
            db.execute(update(Job).values(state="done"))
            db.commit()
        assert wal().stat().st_ino == inode, "every writer used the same log"
    assert database.held.is_open is False and not wal().exists()


def test_a_job_still_waits_for_the_database_and_is_never_left_out() -> None:
    """The state of a job is no note: it waits as long as ever."""
    with SessionLocal() as db:
        jobs.enqueue(db, "a kind nobody knows")
        db.commit()
        assert db.execute(text("PRAGMA busy_timeout")).scalar() == database.BUSY_SECONDS * 1000


@pytest.mark.parametrize("version", [5, 10, 13, 20, 30])
def test_the_steps_of_a_new_version_run_beside_a_held_connection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                                 version: int) -> None:
    """The start opens it only after them; should another process hold the file, they still run, those that make
    tables again too (foreign keys off, outside a transaction), and the backup before them is whole."""
    path = tmp_path / "nexbooks.db"
    with closing(sqlite3.connect(path)) as connection:
        connection.executescript((RECORDS / f"v{version}.sql").read_text(encoding="utf-8"))
        connection.execute(f"PRAGMA user_version = {version}")
        connection.execute("INSERT INTO settings (key, value) VALUES ('kept', '\"yes\"')")
        connection.commit()
    engine = create_engine(f"sqlite:///{path}", poolclass=NullPool, connect_args={"check_same_thread": False})
    database.event.listen(engine, "connect", database._pragmas)
    monkeypatch.setattr(database, "engine", engine)
    copies: list[int] = []

    def copy(**_kwargs: object) -> Path:
        with closing(sqlite3.connect(path)) as live, closing(sqlite3.connect(tmp_path / "copy.db")) as target:
            live.backup(target)
            copies.append(target.execute("PRAGMA user_version").fetchone()[0])
        return path

    monkeypatch.setattr(backups, "create", copy)
    held = HeldDatabase(engine, path)
    assert held.open()
    try:
        database.init_db()
        with engine.connect() as connection:
            assert database.schema_version(connection) == database.SCHEMA_VERSION
            assert connection.execute(text("SELECT value FROM settings WHERE key = 'kept'")).scalar() == '"yes"'
            assert connection.execute(text("PRAGMA foreign_key_check")).all() == []
    finally:
        held.close()
    assert copies == [version]


@pytest.mark.parametrize("fails", [False, True])
def test_a_restore_while_the_database_is_held(client: TestClient, operator: Account, monkeypatch: pytest.MonkeyPatch,
                                              fails: bool) -> None:
    """At the start nothing is held yet; whoever swaps the file later must not go on with the one that is gone."""
    name = backups.create(kind=backups.MANUAL).name
    with SessionLocal() as db:
        db.merge(Setting(key="probe", value="after the backup"))
        db.commit()
    backups.stage_restore(name)
    if fails:
        monkeypatch.setattr(backups, "_end_restored_sessions", lambda _path: 1 / 0)
    assert database.held.is_open is True
    assert backups.apply_pending() is not fails
    assert database.held.is_open is True
    # It holds the file that lies there now: nobody else has it open, and its log is there.
    assert wal().exists()
    with SessionLocal() as db:
        db.merge(Setting(key="later", value="x"))
        db.commit()
    with closing(sqlite3.connect(get_settings().database_path)) as other:
        kept = {row[0] for row in other.execute("SELECT key FROM settings WHERE key IN ('probe', 'later')")}
    assert kept == ({"probe", "later"} if fails else {"later"})
