"""Two blocks of one release that lose their books: the works or the books of the sources they were made for go, and
what is left knows its book by the key alone. There may be one entry per key and release, so the two become one, and
whatever either of them turned down stays turned down. Before, the deletion broke off ("UNIQUE constraint failed:
blocklist.book_key ..."), every night, and with it everything the housekeeping had to do."""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select, update

from app import clock
from app.db import SessionLocal
from app.models import BlocklistEntry, Edition, ForeignBook, Library, ProcureWish, Work
from app.services import libraries
from app.services.discover import foreign, lists
from app.services.procure import blocklist

from .follow_helpers import rows
from .test_procure_blocks_stay import KEY, NAME, a_book, a_work, blocked, release


def block(book: dict[str, int | None], *, reason: str = "by_hand", language: str = "", key: str = KEY,
          info_hash: str = "", protocol: str = "usenet", name: str = NAME) -> int:
    with SessionLocal() as db:
        what = release(name)
        what.info_hash, what.protocol = info_hash, protocol
        row = blocklist.block(db, None, what, work_id=book.get("work_id"), foreign_id=book.get("foreign_id"),
                              reason=reason, language=language, book=key)
        db.commit()
        return int(row.id)


def forgotten(*ids: int) -> None:
    """Nothing named these books for longer than they are kept."""
    with SessionLocal() as db:
        db.execute(update(ForeignBook).where(ForeignBook.id.in_(ids))
                   .values(seen_at=clock.now() - timedelta(days=foreign.KEEP_DAYS + 1)))
        db.commit()


def prune() -> int:
    with SessionLocal() as db:
        return foreign.prune(db)


def delete_work(work: int) -> None:
    with SessionLocal() as db:
        db.delete(db.get(Work, work))
        db.commit()


def test_the_nightly_forgetting_of_the_same_book_from_two_sources(operator: Any) -> None:
    one, two = a_book("dnb:1"), a_book("apple:2")
    block({"foreign_id": one})
    block({"foreign_id": two})
    forgotten(one, two)
    with SessionLocal() as db:
        lists.housekeeping(db)
        assert db.scalar(select(func.count(ForeignBook.id))) == 0
    [entry] = rows(BlocklistEntry)
    assert entry.foreign_id is None and entry.book_key == KEY
    assert blocked(work_id=a_work()), "it waits for the book"
    assert prune() == 0


def test_data_with_a_block_that_waits_already_goes_on_by_itself(operator: Any) -> None:
    """What a server with the error holds: one entry that lost its book in an earlier night, and the next one."""
    one = a_book("dnb:1")
    block({"foreign_id": one})
    forgotten(one)
    assert prune() == 1
    two = a_book("apple:2")
    newer = block({"foreign_id": two})
    forgotten(two)
    assert prune() == 1
    # The one that just lost its book stays: whoever made it a moment ago may still hold its number.
    assert [row.id for row in rows(BlocklistEntry)] == [newer]
    assert blocked(foreign_id=a_book("dnb:3"))


def test_blocks_of_other_releases_books_and_protocols_all_stay(operator: Any) -> None:
    books = [a_book(f"dnb:{number}") for number in range(5)]
    block({"foreign_id": books[0]})
    block({"foreign_id": books[1]}, name="Another.Release-GRP")
    block({"foreign_id": books[2]}, protocol="torrent")
    block({"foreign_id": books[3]}, key="somebody|else")
    kept = block({"foreign_id": books[4]})
    forgotten(*books[:4])
    assert prune() == 4
    assert len(rows(BlocklistEntry)) == 5
    # A book that is not forgotten keeps its entry.
    with SessionLocal() as db:
        assert db.get(BlocklistEntry, kept).foreign_id == books[4]


def test_many_books_at_once(operator: Any) -> None:
    books = [a_book(f"dnb:{number}") for number in range(30)]
    for book in books:
        block({"foreign_id": book})
    forgotten(*books)
    assert prune() == 30
    assert len(rows(BlocklistEntry)) == 1


def counts(languages: tuple[str, ...]) -> bool:
    """Whether a wish for the book in these languages is kept from the release."""
    work = a_work()
    with SessionLocal() as db:
        found = blocklist.blocked_for(db, work_id=work, foreign_id=None, key=KEY, languages=languages)
        db.rollback()
        return blocklist.matches(found, NAME, "usenet")


@pytest.mark.parametrize("turned", [False, True])
def test_the_block_for_every_language_wins_over_the_one_for_some(operator: Any, turned: bool) -> None:
    """One wish turned it down because it is English, a person because it is damaged: a wish for English books must not
    take it either."""
    makes: list[Callable[[int], int]] = [
        lambda book: block({"foreign_id": book}, reason="other_language", language="en"),
        lambda book: block({"foreign_id": book}, reason="damaged"),
    ]
    books = [a_book("dnb:1"), a_book("apple:2")]
    for book, make in zip(books, reversed(makes) if turned else makes, strict=True):
        make(book)
    forgotten(*books)
    assert prune() == 2
    [entry] = rows(BlocklistEntry)
    assert entry.reason == "damaged"
    assert counts(("en",)) and counts(("de",))


def test_two_languages_that_disagree_turn_it_down_for_every_wish(operator: Any) -> None:
    books = [a_book("dnb:1"), a_book("apple:2")]
    block({"foreign_id": books[0]}, reason="other_language", language="en")
    block({"foreign_id": books[1]}, reason="other_language", language="fr")
    forgotten(*books)
    assert prune() == 2
    assert counts(("en",)) and counts(("fr",)) and counts(("de",))


def test_one_language_stays_a_block_for_the_others_only(operator: Any) -> None:
    books = [a_book("dnb:1"), a_book("apple:2")]
    for book in books:
        block({"foreign_id": book}, reason="other_language", language="en")
    forgotten(*books)
    assert prune() == 2
    assert counts(("de",)) and not counts(("en",))


def test_the_hash_and_the_library_of_the_one_that_goes_are_kept(operator: Any, tmp_path: Path) -> None:
    books = [a_book("dnb:1"), a_book("apple:2")]
    with SessionLocal() as db:
        library = Library(name="Books", path=str(tmp_path), kind="ebook", scan_enabled=False, created_at=clock.now())
        db.add(library)
        db.commit()
        library_id = library.id
    first = block({"foreign_id": books[0]}, info_hash="ab" * 20, protocol="torrent")
    block({"foreign_id": books[1]}, protocol="torrent")
    with SessionLocal() as db:
        db.execute(update(BlocklistEntry).where(BlocklistEntry.id == first).values(library_id=library_id))
        db.commit()
    forgotten(*books)
    assert prune() == 2
    [entry] = rows(BlocklistEntry)
    assert entry.info_hash == "ab" * 20 and entry.library_id == library_id


# --- Works ----------------------------------------------------------------------------------------------------------


def test_a_work_that_goes_while_the_block_of_an_earlier_one_waits(operator: Any) -> None:
    one, two = a_work(), a_work()
    block({"work_id": one})
    block({"work_id": two})
    delete_work(one)
    delete_work(two)
    assert len(rows(BlocklistEntry)) == 1
    assert blocked(work_id=a_work())


def test_two_works_that_go_together(operator: Any) -> None:
    works = [a_work(), a_work()]
    for work in works:
        block({"work_id": work})
    with SessionLocal() as db:
        for work in works:
            db.delete(db.get(Work, work))
        db.commit()
    assert len(rows(BlocklistEntry)) == 1
    assert blocked(work_id=a_work())


def test_a_library_that_is_removed_with_two_works_of_one_book(operator: Any, tmp_path: Path) -> None:
    works = [a_work(), a_work()]
    with SessionLocal() as db:
        library = Library(name="Books", path=str(tmp_path), kind="ebook", scan_enabled=False, created_at=clock.now())
        db.add(library)
        db.flush()
        for number, work in enumerate(works):
            db.add(Edition(work_id=work, library_id=library.id, kind="ebook", title=f"Die Nebelbahn {number}"))
        db.commit()
        library_id = library.id
    for work in works:
        block({"work_id": work})
    with SessionLocal() as db:
        libraries.remove(db, db.get(Library, library_id))
    assert len(rows(BlocklistEntry)) == 1
    assert blocked(work_id=a_work())


def test_a_block_of_the_work_that_stays_is_left_alone(operator: Any) -> None:
    stays, goes = a_work(), a_work()
    own = block({"work_id": stays})
    block({"work_id": goes})
    delete_work(goes)
    entries = {row.id: row for row in rows(BlocklistEntry)}
    assert len(entries) == 2 and entries[own].work_id == stays


# ---- What the nightly forgetting leaves alone ----------------------------------------------------------------------


@pytest.mark.parametrize("state", ["waiting", "searching", "not_found", "idle", "upgrade", "loading"])
def test_a_book_somebody_still_waits_for_is_not_forgotten(operator: Any, state: str) -> None:
    """A wish may wait for months (the book is not out yet, or no indexer has it) while no list names the book. Its
    deletion would take the wish with it, and nobody would learn of it."""
    waits, over, nobodys = a_book("dnb:1"), a_book("apple:2"), a_book("dnb:3")
    with SessionLocal() as db:
        db.add(ProcureWish(user_id=operator.id, foreign_id=waits, kind="ebook", language="de", state=state))
        db.add(ProcureWish(user_id=operator.id, foreign_id=over, kind="ebook", language="de", state="done"))
        db.commit()
    forgotten(waits, over, nobodys)
    assert prune() == 2
    assert [row.id for row in rows(ForeignBook)] == [waits]
    assert [row.state for row in rows(ProcureWish)] == [state]
