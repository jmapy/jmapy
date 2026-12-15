# Copyright (c) 2026 Nathan Zilora
# SPDX-License-Identifier: MIT

"""Requests and uploads take turns: as many at once as the server allows."""

import asyncio

import pytest

from jmapy.auth import BasicLogin
from jmapy.capability.core import Core
from jmapy.capability.core.transport import Limiter
from jmapy.session import JMAPSession, start_session
from tests.fakes import (
    EMAIL,
    PASSWORD,
    FakeJMAPServer,
    NotesCapability,
    connected,
    eventually,
    serve,
)


class Turns:
    """Tasks that each take a turn of `limiter`, and hold it until told to leave."""

    def __init__(self, limiter: Limiter) -> None:
        self.limiter: Limiter = limiter
        self.holding: list[str] = []
        """Those that hold a turn now, in the order they were given it."""
        self.tasks: dict[str, asyncio.Task[None]] = {}
        self._leave: dict[str, asyncio.Event] = {}

    def take(self, *names: str) -> None:
        """Have a task for each of `names` ask for a turn, in that order."""
        for name in names:
            self._leave[name] = asyncio.Event()
            self.tasks[name] = asyncio.create_task(self._hold(name))

    async def _hold(self, name: str) -> None:
        async with self.limiter.turn():
            self.holding.append(name)
            try:
                _ = await self._leave[name].wait()
            finally:
                self.holding.remove(name)

    async def leave(self, *names: str) -> None:
        """Have each of `names` give its turn up, and wait until it has."""
        for name in names:
            self._leave[name].set()
            await self.tasks[name]

    async def hold(self, *names: str) -> None:
        """Wait until exactly `names` hold a turn, and see that they go on to."""
        await eventually(lambda: self.holding == [*names])
        await asyncio.sleep(0.02)
        assert self.holding == [*names]


def test_turns_are_given_in_order_to_as_many_at_once_as_the_limit() -> None:
    async def scenario() -> None:
        turns = Turns(Limiter(lambda: 2))
        turns.take("a", "b", "c", "d")

        await turns.hold("a", "b")
        await turns.leave("a")
        await turns.hold("b", "c")
        await turns.leave("c")
        await turns.hold("b", "d")
        await turns.leave("b", "d")
        assert turns.holding == []

    asyncio.run(scenario())


def test_a_limit_that_changes_is_followed_once_told() -> None:
    async def scenario() -> None:
        limit = 1
        limiter = Limiter(lambda: limit)
        turns = Turns(limiter)
        turns.take("a", "b", "c", "d")
        await turns.hold("a")

        limit = 3
        limiter.admit()
        await turns.hold("a", "b", "c")

        # A smaller one takes no turn back, but gives none until there is room.
        limit = 1
        limiter.admit()
        await turns.leave("a")
        await turns.hold("b", "c")
        await turns.leave("b", "c")
        await turns.hold("d")
        await turns.leave("d")

    asyncio.run(scenario())


def test_a_limit_of_none_at_once_still_gives_one_turn() -> None:
    async def scenario() -> None:
        turns = Turns(Limiter(lambda: 0))
        turns.take("a", "b")

        await turns.hold("a")
        await turns.leave("a")
        await turns.hold("b")
        await turns.leave("b")

    asyncio.run(scenario())


def test_one_that_gives_up_waiting_is_passed_over() -> None:
    async def scenario() -> None:
        turns = Turns(Limiter(lambda: 1))
        turns.take("a", "b", "c")
        await turns.hold("a")

        _ = turns.tasks["b"].cancel()
        await turns.leave("a")
        await turns.hold("c")
        await turns.leave("c")
        assert turns.tasks["b"].cancelled()

    asyncio.run(scenario())


def test_a_turn_given_to_one_as_it_gives_up_goes_to_the_next() -> None:
    async def scenario() -> None:
        limit = 1
        limiter = Limiter(lambda: limit)
        turns = Turns(limiter)
        turns.take("a", "b", "c")
        await turns.hold("a")

        # Given its turn, and cancelled before it runs to take it.
        limit = 2
        limiter.admit()
        _ = turns.tasks["b"].cancel()
        await turns.hold("a", "c")
        await turns.leave("a", "c")
        assert turns.tasks["b"].cancelled()
        assert not limiter.busy

    asyncio.run(scenario())


def test_idle_waits_for_the_turns_taken_and_those_waited_for() -> None:
    async def scenario() -> None:
        limiter = Limiter(lambda: 1)
        turns = Turns(limiter)
        # At once, with none taken.
        await limiter.idle()
        turns.take("a", "b")
        await turns.hold("a")

        idle = asyncio.create_task(limiter.idle())
        gave_up = asyncio.create_task(limiter.idle())
        await asyncio.sleep(0)
        _ = gave_up.cancel()
        await turns.leave("a")
        await turns.hold("b")
        assert not idle.done()
        await turns.leave("b")
        async with asyncio.timeout(1):
            await idle
        assert gave_up.cancelled()

    asyncio.run(scenario())


async def echo(session: JMAPSession, **args: object) -> dict[str, object]:
    return (await session.execute(Core.echo(args))).expect_first()


def test_a_raised_limit_lets_waiting_requests_go_without_waiting_for_the_rest() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        server.max_concurrent_requests = 1
        async with connected(server) as session:
            slow = asyncio.create_task(echo(session, n=1, sleep=0.5))
            waiting = asyncio.create_task(echo(session, n=2, sleep=0.5))
            await eventually(lambda: server.most_in_flight == 1)
            await asyncio.sleep(0.05)
            assert server.most_in_flight == 1

            server.max_concurrent_requests = 2
            server.session_state = "s2"
            await session.refetch()
            # While the first is still under way.
            await eventually(lambda: server.most_in_flight == 2)
            assert not slow.done()
            assert [(await slow)["n"], (await waiting)["n"]] == [1, 2]

    asyncio.run(scenario())


def test_a_request_given_up_on_gives_its_turn_to_the_next() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        server.max_concurrent_requests = 1
        async with connected(server) as session:
            with pytest.raises(TimeoutError):
                async with asyncio.timeout(0.05):
                    _ = await echo(session, sleep=30)

            async with asyncio.timeout(5):
                assert await echo(session, n=2) == {"n": 2}

    asyncio.run(scenario())


def test_a_session_ends_once_its_requests_and_uploads_are_answered() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        server.max_concurrent_requests = 1
        async with connected(server) as session:
            # One under way and one that waits its turn, as the block ends.
            first = asyncio.create_task(echo(session, n=1, sleep=0.1))
            second = asyncio.create_task(echo(session, n=2))
            upload = asyncio.create_task(session.upload(b"x"))
            await eventually(lambda: server.most_in_flight == 1)

        assert first.done()
        assert second.done()
        assert upload.done()
        assert [first.result()["n"], second.result()["n"]] == [1, 2]
        assert upload.result().size == 1

    asyncio.run(scenario())


def test_blobs_are_uploaded_by_a_session_that_isnt_entered() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        async with serve(server) as endpoint:
            session = await start_session(
                BasicLogin(EMAIL, PASSWORD),
                NotesCapability,
                jmap_session_endpoint=endpoint,
            )
            async with asyncio.timeout(5):
                uploaded = await session.upload(b"hi")

            assert uploaded.size == len(b"hi")
            # A request needs it entered, as it did.
            with pytest.raises(RuntimeError, match="has not started"):
                _ = await echo(session)

    asyncio.run(scenario())
