# Copyright (c) 2026 Nathan Zilora
# SPDX-License-Identifier: MIT

import asyncio
from collections.abc import AsyncIterator, Callable
from typing import Any, ClassVar, Self

import pytest

from jmapy.capability.core import Core
from jmapy.errors import JMAPYError, JMAPYMethodError, JMAPYPaginationError
from jmapy.models import JMAPResponse
from jmapy.orm.base import DataType, MethodChain, Reference
from jmapy.orm.get import GetResponse, GettableData
from jmapy.response import Response, _pointer  # pyright: ignore[reportPrivateUsage]
from jmapy.session import JMAPSession
from tests.fakes import ACCOUNT, FakeJMAPServer, Note, connected

type JSON = dict[str, Any]


class UnqueryableNote(GettableData, DataType):  # pyright: ignore[reportUnsafeMultipleInheritance]
    """A note, as a client that knows no Note/query has it."""

    __data_type_name__: ClassVar[str] = "Note"

    title: Reference[Self, str] = Reference[Self, str](str)
    id: Reference[Self, str] = Reference[Self, str](str, init=False)


def notes_server(count: int, max_objects_in_get: int = 5) -> FakeJMAPServer:
    """Make a server of `count` notes, "Note 0" on, that gets at most a few at once."""
    server = FakeJMAPServer()
    server.max_objects_in_get = max_objects_in_get
    for number in range(count):
        _ = server.add_note(f"Note {number}")
    return server


def titles(count: int) -> list[str]:
    return [f"Note {number}" for number in range(count)]


def calls(server: FakeJMAPServer) -> list[list[tuple[str, JSON]]]:
    """List the method calls of each request the server took, without call ids."""
    return [
        [(name, args) for name, args, _ in request["methodCalls"]]  # pyright: ignore[reportAny]
        for request in server.api_requests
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


async def collect[T](items: AsyncIterator[T], into: list[T]) -> None:
    """Add `items` to `into` as they come, so that those before an error stay."""
    async for item in items:
        into.append(item)  # noqa: PERF401


async def paged[T: DataType](
    session: JMAPSession,
    chain: MethodChain[*tuple[Any, ...]],
    data_type: type[T] = Note,
    tag: str | None = None,
) -> list[T]:
    response = await session.execute(chain)
    return [item async for item in response.paginate(data_type, tag)]


def test_a_get_of_everything_that_fits_is_the_one_page() -> None:
    async def scenario() -> None:
        server = notes_server(4)
        async with connected(server) as session:
            notes = await paged(session, Note.get())

        assert [note.title for note in notes] == titles(4)
        assert len(server.api_requests) == 1

    asyncio.run(scenario())


def test_a_get_of_everything_cut_short_goes_on_with_a_query() -> None:
    async def scenario() -> None:
        server = notes_server(12)
        server.truncates_get_all = True
        async with connected(server) as session:
            notes = await paged(session, Note.get(properties=[Note.title]))

        # The first five come again in the query's first page, but only once here.
        assert [note.title for note in notes] == titles(12)
        _, *pages = calls(server)
        assert [[name for name, _ in page] for page in pages] == [
            ["Note/query", "Note/get"]
        ] * 3
        assert [query for (_, query), _ in pages] == [
            {"accountId": ACCOUNT, "position": position, "limit": 5}
            for position in (0, 5, 10)
        ]
        assert all(
            get["properties"] == ["title"] and "ids" not in get for _, (_, get) in pages
        )

    asyncio.run(scenario())


def test_a_get_of_everything_refused_goes_on_with_a_query() -> None:
    async def scenario() -> None:
        server = notes_server(12)
        async with connected(server) as session:
            notes = await paged(session, Note.get())

        assert [note.title for note in notes] == titles(12)
        assert len(server.api_requests) == 4

    asyncio.run(scenario())


def test_a_type_with_no_query_cannot_go_past_a_get_of_everything() -> None:
    async def scenario() -> None:
        server = notes_server(7)
        server.truncates_get_all = True
        notes: list[UnqueryableNote] = []
        async with connected(server) as session:
            response = await session.execute(UnqueryableNote.get())
            with pytest.raises(JMAPYError, match="no /query"):
                await collect(response.paginate(UnqueryableNote), notes)

        # It says so before it gives any, so that none are taken for all of them.
        assert notes == []

    asyncio.run(scenario())


def test_a_type_with_no_query_has_what_fits_in_one_get() -> None:
    async def scenario() -> None:
        async with connected(notes_server(3)) as session:
            notes = await paged(session, UnqueryableNote.get(), UnqueryableNote)

        assert [note.title for note in notes] == titles(3)

    asyncio.run(scenario())


def test_more_ids_than_the_server_takes_are_got_a_few_at_a_time() -> None:
    async def scenario() -> None:
        server = notes_server(12)
        ids = list(server.notes)
        async with connected(server) as session:
            notes = await paged(session, Note.get(ids, properties=[Note.title]))

        assert [note.title for note in notes] == titles(12)
        _, *pages = calls(server)
        assert [[args["ids"] for _, args in page] for page in pages] == [
            [ids[:5]],
            [ids[5:10]],
            [ids[10:]],
        ]
        assert all(args["properties"] == ["title"] for [(_, args)] in pages)

    asyncio.run(scenario())


def test_a_query_goes_on_from_where_its_page_stopped() -> None:
    async def scenario() -> None:
        server = notes_server(12)
        async with connected(server) as session:
            notes = await paged(
                session,
                Note.query(sort=[Note.title], anchor="x", limit=4).then(
                    lambda q: Note.get(q.ids)
                ),
            )

        assert [note.title for note in notes] == titles(12)
        _, *pages = calls(server)
        # The last page is full, so the one after it is asked for, and is empty.
        assert [query for (_, query), _ in pages] == [
            {
                "accountId": ACCOUNT,
                "sort": [{"property": "title"}],
                "position": position,
                "limit": 4,
            }
            for position in (4, 8, 12)
        ]

    asyncio.run(scenario())


def test_a_query_that_counts_its_results_stops_at_the_last() -> None:
    async def scenario() -> None:
        server = notes_server(12)
        async with connected(server) as session:
            notes = await paged(
                session,
                Note.query(limit=4, calculate_total=True).then(
                    lambda q: Note.get(q.ids)
                ),
            )

        assert [note.title for note in notes] == titles(12)
        assert len(server.api_requests) == 3

    asyncio.run(scenario())


def test_an_empty_page_is_the_last_whatever_the_total_says() -> None:
    async def scenario() -> None:
        server = notes_server(3)
        # A page with no ids may not say where it is (RFC 8620 erratum 6605).
        server.query_limit = 0
        async with connected(server) as session:
            notes = await paged(
                session,
                Note.query(calculate_total=True).then(lambda q: Note.get(q.ids)),
            )

        assert notes == []
        assert len(server.api_requests) == 1

    asyncio.run(scenario())


def test_a_query_with_no_limit_is_asked_once_more_in_case_it_was_cut_short() -> None:
    async def scenario() -> None:
        server = notes_server(3)
        async with connected(server) as session:
            notes = await paged(session, Note.query().then(lambda q: Note.get(q.ids)))

        assert [note.title for note in notes] == titles(3)
        _, [(_, query), _] = calls(server)
        assert query == {"accountId": ACCOUNT, "position": 3, "limit": 5}

    asyncio.run(scenario())


def test_a_query_too_big_for_its_get_is_got_a_few_at_a_time_and_goes_on() -> None:
    async def scenario() -> None:
        server = notes_server(12)
        ids = list(server.notes)
        async with connected(server) as session:
            notes = await paged(session, Note.query().then(lambda q: Note.get(q.ids)))

        assert [note.title for note in notes] == titles(12)
        _, *gets, last = calls(server)
        assert [[args["ids"] for _, args in get] for get in gets] == [
            [ids[:5]],
            [ids[5:10]],
            [ids[10:]],
        ]
        assert [name for name, _ in last] == ["Note/query", "Note/get"]

    asyncio.run(scenario())


def test_a_query_the_server_caps_goes_on_in_pages_of_its_cap() -> None:
    async def scenario() -> None:
        server = notes_server(7)
        server.query_limit = 3
        async with connected(server) as session:
            notes = await paged(session, Note.query().then(lambda q: Note.get(q.ids)))

        assert [note.title for note in notes] == titles(7)
        # 3 in the first page and the next, and 1 in the last, which is short.
        assert len(server.api_requests) == 3

    asyncio.run(scenario())


def test_a_get_of_what_changed_is_the_one_page() -> None:
    async def scenario() -> None:
        server = notes_server(3)
        async with connected(server) as session:
            notes = await paged(
                session, Note.changes("0").then(lambda c: Note.get(c.created))
            )

        assert [note.title for note in notes] == titles(3)
        assert len(server.api_requests) == 1

    asyncio.run(scenario())


def test_too_many_changes_to_get_are_got_a_few_at_a_time() -> None:
    async def scenario() -> None:
        server = notes_server(7)
        ids = list(server.notes)
        async with connected(server) as session:
            notes = await paged(
                session, Note.changes("0").then(lambda c: Note.get(c.created))
            )

        assert [note.title for note in notes] == titles(7)
        _, *gets = calls(server)
        assert [[args["ids"] for _, args in get] for get in gets] == [
            [ids[:5]],
            [ids[5:]],
        ]

    asyncio.run(scenario())


def test_an_object_destroyed_between_pages_hides_none_of_the_rest() -> None:
    async def scenario() -> None:
        server = notes_server(12)
        ids = list(server.notes)
        # Once the first page of the query is given, so that the next is one on.
        change_after(server, 2, lambda: server.set({"destroy": [ids[0]]}))
        async with connected(server) as session:
            notes = await paged(session, Note.get(properties=[Note.title]))

        # The first five, then the five that the query's next page had come to,
        # which says that they changed; then the one it passed over and the last.
        assert [note.title for note in notes] == [
            f"Note {number}" for number in (0, 1, 2, 3, 4, 6, 7, 8, 9, 10, 5, 11)
        ]
        _, first, second, *again, missed = calls(server)
        # With no state to hold the first page to, it asks for the one before it.
        assert [name for name, _ in first] == ["Note/get", "Note/query", "Note/get"]
        assert first[0][1]["ids"] == []
        assert [name for name, _ in second] == ["Note/query", "Note/get"]
        # The query again from its start: its ids alone, and the state they are at.
        assert [[name for name, _ in page] for page in again] == [
            ["Note/get", "Note/query", "Note/get"],
            ["Note/query", "Note/get"],
            ["Note/query", "Note/get"],
        ]
        assert [page[-2][1] for page in again] == [
            {"accountId": ACCOUNT, "limit": 5},
            {"accountId": ACCOUNT, "position": 5, "limit": 5},
            {"accountId": ACCOUNT, "position": 10, "limit": 5},
        ]
        assert all(page[-1][1]["ids"] == [] for page in again)
        assert missed == [
            (
                "Note/get",
                {
                    "accountId": ACCOUNT,
                    "ids": [ids[5], ids[11]],
                    "properties": ["title"],
                },
            )
        ]

    asyncio.run(scenario())


def test_a_query_of_the_programs_is_gone_through_again_from_where_it_starts() -> None:
    async def scenario() -> None:
        server = notes_server(12)
        ids = list(server.notes)
        change_after(server, 1, lambda: server.set({"destroy": [ids[0]]}))
        async with connected(server) as session:
            notes = await paged(
                session,
                Note.query(position=2, limit=4).then(lambda q: Note.get(q.ids)),
            )

        assert [note.title for note in notes] == [
            f"Note {number}" for number in (2, 3, 4, 5, 7, 8, 9, 10, 6, 11)
        ]
        _, _, *again, missed = calls(server)
        assert [page[-2][1] for page in again] == [
            {"accountId": ACCOUNT, "position": position, "limit": 4}
            for position in (2, 6, 10)
        ]
        assert missed == [
            ("Note/get", {"accountId": ACCOUNT, "ids": [ids[6], ids[11]]})
        ]

    asyncio.run(scenario())


def test_a_change_while_the_ids_of_a_query_are_got_has_it_gone_through_again() -> None:
    async def scenario() -> None:
        server = notes_server(12)
        # While the ids of the query, too many for one /get, are got a few at a time.
        change_after(server, 2, lambda: server.add_note("Note 12"))
        async with connected(server) as session:
            notes = await paged(session, Note.query().then(lambda q: Note.get(q.ids)))

        assert [note.title for note in notes] == titles(13)
        _, *gets, missed = calls(server)
        assert [[name for name, _ in get] for get in gets] == [
            *[["Note/get"]] * 3,
            ["Note/get", "Note/query", "Note/get"],
            *[["Note/query", "Note/get"]] * 2,
        ]
        assert missed == [("Note/get", {"accountId": ACCOUNT, "ids": [f"n{13}"]})]

    asyncio.run(scenario())


def test_a_change_while_a_query_is_gone_through_again_has_it_tried_once_more() -> None:
    async def scenario() -> None:
        server = notes_server(12)
        ids = list(server.notes)

        def destroy() -> None:
            _ = server.set({"destroy": [ids[0]]})
            # The page that finds the change, then the first of the pass after it.
            change_after(server, 2, lambda: server.add_note("Note 12"))

        change_after(server, 2, destroy)
        async with connected(server) as session:
            notes = await paged(session, Note.get())

        assert sorted(note.title for note in notes) == sorted(titles(13))
        requests = [[name for name, _ in page] for page in calls(server)]
        # One pass given up at its second page, and one that went all the way.
        assert requests[3:] == [
            ["Note/get", "Note/query", "Note/get"],
            ["Note/query", "Note/get"],
            ["Note/get", "Note/query", "Note/get"],
            ["Note/query", "Note/get"],
            ["Note/query", "Note/get"],
            ["Note/get"],
        ]

    asyncio.run(scenario())


def test_pages_a_server_says_are_at_the_start_are_those_asked_for() -> None:
    async def scenario() -> None:
        server = notes_server(12)
        # As Stalwart says of the objects that configure it.
        server.unplaced_pages = True
        async with connected(server) as session:
            every = await paged(session, Note.get())
            requests = len(server.api_requests)
            some = await paged(
                session, Note.query(position=7, limit=2).then(lambda q: Note.get(q.ids))
            )

        assert [note.title for note in every] == titles(12)
        assert requests == 4
        # Nor does one of the program's own go back to before where it started.
        assert [note.title for note in some] == titles(12)[7:]
        assert [query["position"] for (_, query), _ in calls(server)[requests:]] == [
            7,
            9,
            11,
        ]

    asyncio.run(scenario())


def test_a_server_that_says_no_state_is_paged_through_as_it_comes() -> None:
    async def scenario() -> None:
        server = notes_server(12)
        # As Stalwart of the objects that configure it, which can't tell of a change.
        server.stateless = True
        change_after(server, 2, lambda: server.add_note("Note 12"))
        async with connected(server) as session:
            notes = await paged(session, Note.get())

        assert [note.title for note in notes] == titles(13)
        _, first, *rest = calls(server)
        # The state is asked for once: no answer to that is an answer.
        assert [name for name, _ in first] == ["Note/get", "Note/query", "Note/get"]
        assert [[name for name, _ in page] for page in rest] == [
            ["Note/query", "Note/get"]
        ] * 2

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("retries", "requests", "message"),
    [
        (2, 7, "changed while they were paged through, and during each of the 2 tries"),
        (0, 3, "changed while they were paged through\\."),
    ],
)
def test_objects_that_keep_changing_cannot_be_paged_through(
    retries: int, requests: int, message: str
) -> None:
    async def scenario() -> None:
        server = notes_server(12)

        def change() -> None:
            _ = server.add_note("Another")
            server.after_answer = change

        notes: list[Note] = []
        async with connected(server) as session:
            response = await session.execute(Note.get())
            server.after_answer = change
            with pytest.raises(JMAPYPaginationError, match=message) as raised:
                await collect(response.paginate(Note, retries=retries), notes)

        assert (raised.value.method, raised.value.retries) == ("Note/query", retries)
        # Those of the pages before it gave up were given.
        assert [note.title for note in notes] == titles(10)
        assert len(server.api_requests) == requests

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("failing", "chain"),
    [
        ("Note/get", Note.get()),
        ("Note/get", Note.get(["n1"])),
        ("Note/get", Note.query().then(lambda q: Note.get(q.ids))),
        # Its /get fails too, as one whose ids can't be found, but the query's
        # error is the one that says why.
        ("Note/query", Note.query().then(lambda q: Note.get(q.ids))),
    ],
)
def test_a_call_that_failed_raises_its_error(
    failing: str, chain: MethodChain[*tuple[Any, ...]]
) -> None:
    async def scenario() -> None:
        server = notes_server(3)
        server.errors[failing] = "forbidden"
        async with connected(server) as session:
            with pytest.raises(JMAPYMethodError) as raised:
                _ = await paged(session, chain)

        assert raised.value.type == "forbidden"

    asyncio.run(scenario())


def test_a_page_that_fails_raises_its_error() -> None:
    async def scenario() -> None:
        server = notes_server(12)
        async with connected(server) as session:
            response = await session.execute(Note.get())
            server.errors["Note/query"] = "serverFail"
            notes = response.paginate(Note)
            with pytest.raises(JMAPYMethodError, match="serverFail"):
                async for _ in notes:
                    pass

    asyncio.run(scenario())


def test_a_tag_picks_the_get_to_page_through() -> None:
    async def scenario() -> None:
        server = notes_server(3)
        first, second, _ = server.notes
        async with connected(server) as session:
            notes = await paged(
                session,
                Note.get([first]).then(Note.get([second]).tag("second")),
                tag="second",
            )

        assert [note.title for note in notes] == ["Note 1"]

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("chain", "tag", "error"),
    [
        (Core.echo({"a": 1}), None, "made no Note/get call."),
        (Note.get().tag("first"), "second", "made no Note/get call tagged 'second'"),
    ],
)
def test_a_request_with_no_get_to_page_through_raises(
    chain: MethodChain[*tuple[Any, ...]], tag: str | None, error: str
) -> None:
    async def scenario() -> None:
        async with connected(notes_server(1)) as session:
            with pytest.raises(ValueError, match=error):
                _ = await paged(session, chain, tag=tag)

    asyncio.run(scenario())


def test_a_response_made_outside_a_session_has_no_more_pages() -> None:
    chain = Note.get()
    response = Response[GetResponse[Note]](
        JMAPResponse.model_validate(
            {"methodResponses": [], "sessionState": "s1"},
        ),
        tuple(chain.calls),
    )

    async def scenario() -> None:
        with pytest.raises(RuntimeError, match="session's request"):
            async for _ in response.paginate(Note):
                pass

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("path", "found"),
    [
        ("/list/1/id", "d"),
        ("/list/*/id", ["a", "d"]),
        ("/list/*/ids", ["b", "c", "e"]),
        ("/a~1b~0", "slash"),
    ],
)
def test_result_paths_are_read_as_jmap_reads_them(path: str, found: object) -> None:
    data = {
        "list": [{"id": "a", "ids": ["b", "c"]}, {"id": "d", "ids": ["e"]}],
        "a/b~": "slash",
    }

    assert _pointer(data, path) == found
