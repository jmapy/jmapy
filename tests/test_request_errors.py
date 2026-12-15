# Copyright (c) 2026 Nathan Zilora
# SPDX-License-Identifier: MIT

import asyncio
import json

import pytest

from jmapy.capability.core import Core
from jmapy.errors import (
    JMAPYAuthenticationError,
    JMAPYRequestError,
    JMAPYResponseError,
)
from tests.fakes import FakeJMAPServer, connected

LIMIT = "urn:ietf:params:jmap:error:limit"


def test_a_request_the_server_refuses_raises_with_its_problem() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        problem = {
            "type": LIMIT,
            "status": 400,
            "detail": "Too many calls",
            "limit": "maxCallsInRequest",
        }
        async with connected(server) as session:
            server.failure = (400, "application/problem+json", json.dumps(problem))
            with pytest.raises(JMAPYRequestError) as error:
                _ = await session.execute(Core.echo({"n": 1}))

            assert type(error.value) is JMAPYRequestError
            assert error.value.url == session.api_url
            assert error.value.status == 400
            assert error.value.type == LIMIT
            assert error.value.detail == "Too many calls"
            assert error.value.limit == "maxCallsInRequest"
            assert str(error.value) == (
                f"{session.api_url} answered with HTTP 400 ({LIMIT}): Too many calls"
            )

    asyncio.run(scenario())


def test_a_refused_login_raises_an_authentication_error() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        async with connected(server) as session:
            server.failure = (401, "text/html", "<html>who are you?</html>")
            with pytest.raises(JMAPYAuthenticationError) as error:
                _ = await session.execute(Core.echo({"n": 1}))

            assert error.value.status == 401
            assert (error.value.type, error.value.detail) == (None, None)
            assert str(error.value) == f"{session.api_url} answered with HTTP 401"

    asyncio.run(scenario())


def test_an_answer_that_is_not_a_jmap_response_raises() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        async with connected(server) as session:
            server.failure = (200, "text/html", "<html>maintenance</html>")
            with pytest.raises(JMAPYResponseError, match="did not answer with a JMAP"):
                _ = await session.execute(Core.echo({"n": 1}))

    asyncio.run(scenario())


def test_failed_uploads_raise_like_requests() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        async with connected(server) as session:
            server.failure = (503, "text/plain", "busy")
            with pytest.raises(JMAPYRequestError, match="HTTP 503"):
                _ = await session.upload(b"hi")
            server.failure = (200, "text/html", "<html>maintenance</html>")
            with pytest.raises(JMAPYResponseError, match="upload response"):
                _ = await session.upload(b"hi")

    asyncio.run(scenario())
