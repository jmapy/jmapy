# Copyright (c) 2026 Nathan Zilora
# SPDX-License-Identifier: MIT

import asyncio
from collections.abc import Callable, Iterable
from typing import Any, override

import pytest
from pydantic import TypeAdapter

from jmapy.cache import KVCache, MemoryCache
from jmapy.errors import JMAPYCacheFullError, JMAPYMethodError, JMAPYPaginationError
from jmapy.models import ID
from jmapy.session import JMAPSession
from tests.fakes import (
    ACCOUNT,
    NOTES_URN,
    FakeJMAPServer,
    FakeKV,
    Note,
    connected,
    eventually,
)

type JSON = dict[str, Any]


class RecordingCache(MemoryCache[Note]):
    """A memory cache that keeps what it was given in each update."""

    def __init__(self) -> None:
        super().__init__()
        self.updates: list[tuple[str | None, int, int]] = []
        """The state, the number of objects put, and of ids destroyed, of each."""

    @override
    async def update(
        self, state: str | None, put: Iterable[Note] = (), destroy: Iterable[ID] = ()
    ) -> None:
        put, destroy = list(put), list(destroy)
        self.updates.append((state, len(put), len(destroy)))
        await super().update(state, put, destroy)


def note(note_id: str, title: str) -> Note:
    """Make a note as the server gives it."""
    return TypeAdapter(Note).validate_python({"id": note_id, "title": title})


def titles(notes: Iterable[Note]) -> list[str]:
    return sorted(note.title for note in notes)


def calls_of(server: FakeJMAPServer, method: str) -> list[JSON]:
    """List the arguments of every call of `method` the server took, in order."""
    return [
        args
        for request in server.api_requests
        for name, args, _ in request["methodCalls"]  # pyright: ignore[reportAny]
        if name == method
    ]


def change_after(
    server: FakeJMAPServer, answers: int, change: Callable[[], object]
) -> None:
    """Have the server make `change` once it has answered `answers` more requests."""

    def answered() -> None:
        nonlocal answers
        answers -= 1
        if answers:
            server.after_answer = answered
        else:
            _ = change()

    server.after_answer = answered


async def pushing(session: JMAPSession) -> None:
    """Wait until the server can push changes to `session`."""
    await eventually(lambda: session.core.push_connected)


def test_a_repository_mirrors_the_server_and_follows_its_pushes() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        shopping = server.add_note("Shopping")
        async with connected(server) as session:
            notes = await session.add_repo(Note)
            await pushing(session)

            assert titles(await notes.get_all()) == ["Shopping"]
            assert titles(await notes.get_all()) == ["Shopping"]
            assert len(server.api_requests) == 1
            assert server.event_requests == [
                {"types": "Note", "closeafter": "no", "ping": "15"}
            ]

            _, result = server.set(
                {
                    "create": {"k": {"title": "Chores"}},
                    "update": {shopping: {"title": "Groceries"}},
                }
            )
            chores = cast_id(result["created"]["k"]["id"])  # pyright: ignore[reportAny]
            await eventually(lambda: notes.need_sync)

            assert (await notes.get(shopping)).title == "Groceries"
            assert (await notes.get(chores)).title == "Chores"
            assert not notes.need_sync

            _ = server.set({"destroy": [shopping]})
            await eventually(lambda: notes.need_sync)

            assert [n.id for n in await notes.get_all()] == [chores]
            with pytest.raises(
                ValueError, match=f"'{shopping}' does not exist in <Repository of Note"
            ):
                _ = await notes.get(shopping)

    asyncio.run(scenario())


def cast_id(value: object) -> ID:
    assert isinstance(value, str)
    return value


def test_one_repository_per_type_and_account_which_the_session_finds() -> None:
    async def scenario() -> None:
        async with connected(FakeJMAPServer()) as session:
            mine = await session.add_repo(Note)
            theirs = await session.add_repo(Note, "a2")
            with pytest.raises(ValueError, match="already has a repository"):
                _ = await session.add_repo(Note, ACCOUNT)

            assert (mine.account_id, theirs.account_id) == (ACCOUNT, "a2")
            assert session.repository(Note) is mine
            assert session.repository("Note", "a2") is theirs
            assert session.repository(Note, "a3") is None
            assert session.repository("Mailbox") is None
            assert session.repositories() == [mine, theirs]

    asyncio.run(scenario())


def test_a_repository_needs_an_account_if_the_server_names_no_primary_one() -> None:
    async def scenario() -> None:
        async with connected(FakeJMAPServer()) as session:
            del session._values.primary_accounts[NOTES_URN]  # pyright: ignore[reportPrivateUsage]  # noqa: SLF001

            with pytest.raises(ValueError, match="give add_repo the account"):
                _ = await session.add_repo(Note)
            assert session.repository(Note) is None
            notes = await session.add_repo(Note, ACCOUNT)
            assert session.repository(Note, ACCOUNT) is notes

    asyncio.run(scenario())


def test_a_first_load_too_big_for_one_get_comes_a_page_at_a_time() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        server.max_objects_in_get = 5
        server.truncates_get_all = True
        for number in range(12):
            _ = server.add_note(f"Note {number:02}")
        cache = RecordingCache()
        async with connected(server) as session:
            notes = await session.add_repo(Note, cache=cache)

            assert titles(await notes.get_all()) == [f"Note {n:02}" for n in range(12)]

        # Stored as they came, and at a state only once all are there.
        assert cache.updates == [(None, 5, 0), (None, 5, 0), ("12", 2, 0)]

    asyncio.run(scenario())


def test_an_object_destroyed_during_a_load_hides_none_of_the_rest() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        server.max_objects_in_get = 3
        ids = [server.add_note(f"Note {number}") for number in range(8)]
        async with connected(server) as session:
            notes = await session.add_repo(Note)
            # Once the first page is given: the pages after it are each one on.
            change_after(server, 2, lambda: server.set({"destroy": [ids[0]]}))

            # The one a page passed over, "Note 3", is there with the rest.
            assert set(titles(await notes.get_all())) >= {
                f"Note {number}" for number in range(1, 8)
            }
            # And the one destroyed is gone once it catches up, as after any load.
            await notes.refresh()
            assert titles(await notes.get_all()) == [f"Note {n}" for n in range(1, 8)]

    asyncio.run(scenario())


def test_a_load_of_objects_that_keep_changing_raises_and_is_made_again() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        server.max_objects_in_get = 3
        for number in range(8):
            _ = server.add_note(f"Note {number}")
        async with connected(server) as session:
            notes = await session.add_repo(Note)
            assert notes.retries == 3
            notes.retries = 0
            change_after(server, 2, lambda: server.add_note("Note 8"))

            with pytest.raises(JMAPYPaginationError, match="Note/query"):
                _ = await notes.get_all()
            assert notes.need_sync
            assert titles(await notes.get_all()) == [f"Note {n}" for n in range(9)]

    asyncio.run(scenario())


def test_more_changes_than_one_answer_holds_come_in_rounds() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        server.max_objects_in_get = 2
        _ = server.add_note("A")
        async with connected(server) as session:
            notes = await session.add_repo(Note)
            _ = await notes.get_all()
            for title in "BCDE":
                _ = server.add_note(title)
            await notes.refresh()
            changes = calls_of(server, "Note/changes")

            assert titles(await notes.get_all()) == ["A", "B", "C", "D", "E"]

        # Two rounds of at most two changes each.
        assert [args["sinceState"] for args in changes] == ["1", "3"]
        assert all(args["maxChanges"] == 2 for args in changes)

    asyncio.run(scenario())


def test_reads_at_once_share_one_catch_up() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        _ = server.add_note("A")
        async with connected(server) as session:
            notes = await session.add_repo(Note)
            await pushing(session)
            _ = await notes.get_all()
            requests = len(server.api_requests)

            _ = server.add_note("B")
            await eventually(lambda: notes.need_sync)
            first, second = await asyncio.gather(notes.get_all(), notes.get_all())

            assert titles(first) == titles(second) == ["A", "B"]
            assert len(server.api_requests) == requests + 1

    asyncio.run(scenario())


def test_a_repository_too_far_behind_loads_everything_again() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        first = server.add_note("A")
        async with connected(server) as session:
            notes = await session.add_repo(Note)
            _ = await notes.get_all()
            _ = server.add_note("B")
            _ = server.set({"destroy": [first]})
            # The server no longer knows what changed since the repository's state.
            server.oldest_state = server.state

            await notes.refresh()

            assert titles(await notes.get_all()) == ["B"]

    asyncio.run(scenario())


def test_a_change_made_while_catching_up_is_caught_up_on_next() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        _ = server.add_note("A")
        async with connected(server) as session:
            notes = await session.add_repo(Note)
            await pushing(session)
            _ = await notes.get_all()

            _ = server.add_note("B")
            # Made once the catch-up's answer is written, so it isn't in it.
            server.after_answer = lambda: server.add_note("Late")
            await notes.refresh()
            await eventually(lambda: notes.need_sync)

            assert titles(await notes.get_all()) == ["A", "B", "Late"]

    asyncio.run(scenario())


def test_without_push_every_read_catches_up() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        server.push_refused = True
        _ = server.add_note("A")
        async with connected(server) as session:
            notes = await session.add_repo(Note)
            await eventually(lambda: bool(server.event_requests))

            assert titles(await notes.get_all()) == ["A"]
            _ = server.add_note("B")
            assert notes.need_sync
            assert titles(await notes.get_all()) == ["A", "B"]
            assert not session.core.push_connected

    asyncio.run(scenario())


def test_a_repository_catches_up_once_push_connects_again() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        _ = server.add_note("A")
        async with connected(server) as session:
            session.core.push_retry_delay = 0.01
            notes = await session.add_repo(Note)
            await pushing(session)
            _ = await notes.get_all()
            assert not notes.need_sync

            server.hang_up()
            await eventually(lambda: len(server.event_requests) == 2)
            await pushing(session)

            # What the server pushed with no connection is lost.
            assert notes.need_sync

    asyncio.run(scenario())


def test_a_repository_of_an_account_the_session_does_not_list_always_catches_up() -> (
    None
):
    async def scenario() -> None:
        server = FakeJMAPServer()
        _ = server.add_note("A")
        async with connected(server) as session:
            mine = await session.add_repo(Note)
            # One the user may reach, and is subscribed to nothing in.
            theirs = await session.add_repo(Note, "a2")
            await pushing(session)
            assert titles(await mine.get_all()) == ["A"]
            assert titles(await theirs.get_all()) == ["A"]

            # The server pushes nothing of it (RFC 9670, section 1.4).
            assert session.core.is_pushed("Note")
            assert session.core.is_pushed("Note", ACCOUNT)
            assert not session.core.is_pushed("Note", "a2")
            assert (mine.need_sync, theirs.need_sync) == (False, True)
            asked = len(server.api_requests)
            _ = await mine.get_all()
            assert len(server.api_requests) == asked
            _ = await theirs.get_all()
            assert len(server.api_requests) == asked + 1

    asyncio.run(scenario())


def test_a_repository_catches_up_once_when_the_session_comes_to_list_its_account() -> (
    None
):
    async def scenario() -> None:
        server = FakeJMAPServer()
        _ = server.add_note("A")
        async with connected(server) as session:
            mine = await session.add_repo(Note)
            theirs = await session.add_repo(Note, "a2")
            await pushing(session)
            _ = await mine.get_all()
            _ = await theirs.get_all()

            # As when the user subscribes to something in it: the session resource
            # changes, which the answer to the next request says.
            server.accounts = {
                "a2": {
                    "name": "Sales",
                    "isPersonal": False,
                    "isReadOnly": True,
                    "accountCapabilities": {NOTES_URN: {"canShare": False}},
                }
            }
            server.session_state = "s2"
            _ = await theirs.get_all()
            assert "a2" in session.accounts

            # A change made before the server began to push it may be unseen, but
            # only of the account that is new to the session.
            assert (mine.need_sync, theirs.need_sync) == (False, True)
            asked = len(server.api_requests)
            _ = await theirs.get_all()
            assert len(server.api_requests) == asked + 1
            # From now on it is pushed, as the user's own is.
            assert not theirs.need_sync
            _ = await theirs.get_all()
            assert len(server.api_requests) == asked + 1

    asyncio.run(scenario())


@pytest.mark.usefixtures("sources")
def test_the_programs_own_changes_show_in_its_next_read() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        _ = server.add_note("A")
        async with connected(server) as session:
            # A change with no repository to tell.
            _ = await session.execute(Note.set(create={"k": Note(title="B")}))
            notes = await session.add_repo(Note)
            await pushing(session)
            _ = await notes.get_all()

            # The server's pushes go nowhere here: the session learns of the
            # change from the /set's answer.
            _ = await session.execute(Note.get([]))
            assert not notes.need_sync
            _ = await session.execute(Note.set(create={"k": Note(title="C")}))
            assert notes.need_sync

            assert titles(await notes.get_all()) == ["A", "B", "C"]

    asyncio.run(scenario())


def test_a_failed_catch_up_is_tried_again_on_the_next_read() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        _ = server.add_note("A")
        async with connected(server) as session:
            notes = await session.add_repo(Note)
            await pushing(session)
            _ = await notes.get_all()
            _ = server.add_note("B")
            server.errors["Note/changes"] = "serverFail"

            with pytest.raises(JMAPYMethodError, match="serverFail"):
                await notes.refresh()
            assert notes.need_sync

            del server.errors["Note/changes"]
            assert titles(await notes.get_all()) == ["A", "B"]

    asyncio.run(scenario())


def test_a_cache_that_outlasts_its_session_lets_the_next_catch_up_from_it() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        first = server.add_note("A")
        _ = server.add_note("B")
        store = FakeKV()
        async with connected(server) as session:
            cache = KVCache(store, Note, "app:a1:Note")
            _ = await (await session.add_repo(Note, cache=cache)).get_all()

        _ = server.add_note("C")
        _ = server.set({"destroy": [first]})
        requests = len(server.api_requests)
        async with connected(server) as session:
            cache = KVCache(store, Note, "app:a1:Note")
            notes = await session.add_repo(Note, cache=cache)

            assert titles(await notes.get_all()) == ["B", "C"]

        # One catch-up from the state it had, and no load.
        [request] = server.api_requests[requests:]
        [(name, args, _), *_] = request["methodCalls"]  # pyright: ignore[reportAny]
        assert (name, args["sinceState"]) == ("Note/changes", "2")

    asyncio.run(scenario())


def test_an_object_a_dirty_cache_lost_is_asked_of_the_server() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        first, second = server.add_note("A"), server.add_note("B")
        store = FakeKV()
        async with connected(server) as session:
            cache = KVCache(store, Note, "app:a1:Note")
            notes = await session.add_repo(Note, cache=cache)
            await pushing(session)
            _ = await notes.get_all()
            assert not notes.need_sync
            # As a store that drops a key to make room does: nothing says so.
            store.hashes.clear()
            requests = len(server.api_requests)

            assert (await notes.get(first)).title == "A"
            [request] = server.api_requests[requests:]
            assert request["methodCalls"][0][:2] == [
                "Note/get",
                {"accountId": ACCOUNT, "ids": [first]},
            ]
            # The next read loads them again, so that the cache has them.
            assert notes.need_sync
            assert (await notes.get(second)).title == "B"
            assert not cache.is_dirty
            assert len(server.api_requests) == requests + 2

    asyncio.run(scenario())


def test_an_object_neither_a_dirty_cache_nor_the_server_has_does_not_exist() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        _ = server.add_note("A")
        store = FakeKV()
        async with connected(server) as session:
            cache = KVCache(store, Note, "app:a1:Note")
            notes = await session.add_repo(Note, cache=cache)
            await pushing(session)
            _ = await notes.get_all()
            store.hashes.clear()

            with pytest.raises(ValueError, match="'n9' does not exist"):
                _ = await notes.get("n9")
            assert calls_of(server, "Note/get")[-1]["ids"] == ["n9"]
            # Nor one that a cache with every object hasn't, which isn't asked after.
            _ = await notes.get_all()
            requests = len(server.api_requests)
            with pytest.raises(ValueError, match="'n9' does not exist"):
                _ = await notes.get("n9")
            assert len(server.api_requests) == requests

    asyncio.run(scenario())


def test_the_objects_of_a_dirty_cache_are_loaded_again_to_be_listed() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        server.max_objects_in_get = 2
        for title in "ABCDE":
            _ = server.add_note(title)
        store = FakeKV()
        async with connected(server) as session:
            cache = KVCache(store, Note, "app:a1:Note")
            notes = await session.add_repo(Note, cache=cache)
            await pushing(session)
            assert titles(await notes.get_all()) == list("ABCDE")
            store.hashes.clear()
            requests = len(server.api_requests)

            # Those the server gave, a page at a time, and not what the cache has.
            assert titles(await notes.get_all()) == list("ABCDE")
            assert len(server.api_requests) > requests
            # Which it has again.
            assert not cache.is_dirty
            requests = len(server.api_requests)
            assert titles(await notes.get_all()) == list("ABCDE")
            assert len(server.api_requests) == requests

    asyncio.run(scenario())


def test_a_push_of_the_state_the_cache_is_at_changes_nothing() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        _ = server.add_note("A")
        async with connected(server) as session:
            notes = await session.add_repo(Note)
            await pushing(session)
            _ = await notes.get_all()

            await notes.new_state("1")
            assert not notes.need_sync
            await notes.new_state("2")
            assert notes.need_sync

    asyncio.run(scenario())


class BrokenCache(MemoryCache[Note]):
    """A memory cache that, once broken, can't say what state it is at."""

    def __init__(self) -> None:
        super().__init__()
        self.broken: bool = False

    @override
    async def state(self) -> str | None:
        if self.broken:
            msg = "The store is down"
            raise ConnectionError(msg)
        return await super().state()


def test_a_cache_that_cannot_say_its_state_is_taken_to_be_behind() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        _ = server.add_note("A")
        cache = BrokenCache()
        async with connected(server) as session:
            notes = await session.add_repo(Note, cache=cache)
            await pushing(session)
            _ = await notes.get_all()
            cache.broken = True

            # Neither the push nor the /set that tells it fails for it.
            await notes.new_state("1")
            assert notes.need_sync
            # The read that catches up finds why.
            with pytest.raises(ConnectionError, match="The store is down"):
                _ = await notes.get_all()

    asyncio.run(scenario())


def test_a_repository_too_big_for_its_cache_raises_on_reading() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        for title in "ABCDE":
            _ = server.add_note(title)
        async with connected(server) as session:
            notes = await session.add_repo(Note, cache=MemoryCache(max_items=3))

            with pytest.raises(
                JMAPYCacheFullError, match="at most 3 objects can't hold 5"
            ):
                _ = await notes.get_all()
            assert notes.need_sync

    asyncio.run(scenario())
