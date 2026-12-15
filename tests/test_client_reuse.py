# Copyright (c) 2026 Nathan Zilora
# SPDX-License-Identifier: MIT

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import cast, override

import pytest
from aiohttp import ClientSession, TCPConnector

from jmapy.auth import BasicLogin
from jmapy.capability.core import Core
from jmapy.models import SessionResponse
from jmapy.session import JMAPSession, start_session
from tests.fakes import (
    EMAIL,
    NOTES_URN,
    PASSWORD,
    FakeJMAPServer,
    NotesCapability,
    connected,
    serve,
    session_resource,
)

_CANNOT_START = "cannot start"


def _transfer_connections(server: FakeJMAPServer) -> list[object]:
    """Return each API call's, upload's and download's connection (not discovery's)."""
    return [
        connection
        for path, connection in server.connections
        if path.startswith(("/api/", "/upload/", "/download/"))
    ]


class _NotesThatFailToStart(NotesCapability):
    """Notes that use the session's HTTP client while starting, then fail to."""

    used: ClientSession | None = None

    @override
    @asynccontextmanager
    async def lifespan(self) -> AsyncGenerator[None]:
        async with self.session.http_client() as client:
            self.used = client
            if not client.closed:
                raise RuntimeError(_CANNOT_START)
        yield


def test_a_running_session_sends_every_request_over_one_connection() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        async with connected(server) as session:
            assert session.reuse_client
            for n in range(3):
                _ = await session.execute(Core.echo({"n": n}))
            uploaded = await session.upload(b"hi")
            assert uploaded.blob_id is not None
            blob = [b async for b in session.download(uploaded.blob_id)]

        assert blob == [b"hi"]
        transfers = _transfer_connections(server)
        assert len(transfers) == 5
        assert len({id(connection) for connection in transfers}) == 1

    asyncio.run(scenario())


def test_reuse_can_be_turned_off_for_a_connection_per_request() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        async with connected(server, reuse_client=False) as session:
            assert not session.reuse_client
            for n in range(3):
                _ = await session.execute(Core.echo({"n": n}))

        transfers = _transfer_connections(server)
        assert len(transfers) == 3
        assert len({id(connection) for connection in transfers}) == 3

    asyncio.run(scenario())


def test_the_shared_client_lasts_exactly_as_long_as_the_session_runs() -> None:
    async def scenario() -> None:
        async with connected(FakeJMAPServer()) as session:
            async with session.http_client() as first:
                pass
            async with session.http_client() as second:
                assert second is first
            assert not first.closed

        assert first.closed
        # A stopped session still works, with a client of its own per request.
        async with session.http_client() as outside:
            assert outside is not first
            assert not outside.closed
        assert outside.closed

    asyncio.run(scenario())


def test_a_session_that_fails_to_start_closes_its_shared_client() -> None:
    async def scenario() -> None:
        values = SessionResponse.model_validate(
            session_resource("https://jmap.example.com")
        )
        session = JMAPSession(
            BasicLogin(EMAIL, PASSWORD), values, _NotesThatFailToStart
        )
        with pytest.raises(RuntimeError, match=_CANNOT_START):
            _ = await session.__aenter__()

        notes = cast("_NotesThatFailToStart", session.capabilities[NOTES_URN])
        assert notes.used is not None
        assert notes.used.closed

    asyncio.run(scenario())


def test_sessions_given_one_connector_share_its_connections() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        connector = TCPConnector()
        try:
            async with serve(server) as endpoint:
                for n in range(2):
                    async with start_session(
                        BasicLogin(EMAIL, PASSWORD),
                        NotesCapability,
                        jmap_session_endpoint=endpoint,
                        connector=connector,
                    ) as session:
                        _ = await session.execute(Core.echo({"n": n}))
                    assert not connector.closed
        finally:
            await connector.close()

        transfers = _transfer_connections(server)
        assert len(transfers) == 2
        assert len({id(connection) for connection in transfers}) == 1

    asyncio.run(scenario())
