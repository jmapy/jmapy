# Copyright (c) 2026 Nathan Zilora
# SPDX-License-Identifier: MIT

"""JMAP over WebSocket (RFC 8887): requests, and pushes, over one connection."""

import asyncio
import json
import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import cast

import pytest
from aiohttp import (
    ClientConnectionError,
    ClientConnectionResetError,
    ClientTimeout,
    ClientWebSocketResponse,
    encode_basic_auth,
)

from jmapy.auth import BasicLogin
from jmapy.capability.core import Core
from jmapy.capability.core.websocket import WEBSOCKET_URN
from jmapy.errors import (
    JMAPYAuthenticationError,
    JMAPYConnectionError,
    JMAPYRequestError,
    JMAPYResponseError,
)
from jmapy.models import SessionResponse
from jmapy.session import JMAPSession, start_session
from tests.fakes import (
    ACCOUNT,
    EMAIL,
    JSON,
    NOT_JSON,
    NOT_REQUEST,
    NOTES_URN,
    PASSWORD,
    UNKNOWN_CAPABILITY,
    FakeJMAPServer,
    Note,
    NotesCapability,
    eventually,
    serve,
    session_resource,
    state_change,
)

repeated = pytest.mark.repeat(5)
"""
For tests whose connections race each other: each run of the suite runs them
several times, so that one passing by luck of timing shows.
"""


@asynccontextmanager
async def ws_session(
    server: FakeJMAPServer,
    *,
    enable_sse: bool = True,
    enable_ws: bool = True,
    accept_language: str | None = None,
    retry: float = 0.05,
) -> AsyncGenerator[JMAPSession]:
    """Start and enter a session on `server`, which has a WebSocket."""
    server.websocket = True
    async with (
        serve(server) as endpoint,
        start_session(
            BasicLogin(EMAIL, PASSWORD),
            NotesCapability,
            jmap_session_endpoint=endpoint,
            enable_sse=enable_sse,
            enable_ws=enable_ws,
            accept_language=accept_language,
        ) as session,
    ):
        # Before the first connection is tried, which waits for the block.
        session.core.push_retry_delay = retry
        yield session


async def echo(session: JMAPSession, **args: object) -> dict[str, object]:
    return (await session.execute(Core.echo(args))).expect_first()


def numbers(requests: list[JSON]) -> list[object]:
    """Return the `n` that each request's Core/echo was given."""
    return [request["methodCalls"][0][1]["n"] for request in requests]


def enables(server: FakeJMAPServer) -> list[object]:
    """Return the dataTypes of each WebSocketPushEnable the server was sent."""
    return [
        message["dataTypes"]
        for message in server.ws_received
        if isinstance(message, dict) and message["@type"] == "WebSocketPushEnable"
    ]


def test_requests_go_over_the_websocket_while_it_is_open(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def scenario() -> None:
        caplog.set_level(logging.WARNING, "jmapy.capability.core")
        server = FakeJMAPServer()
        server.ws_refused = True
        async with ws_session(server) as session:
            websocket = session.core.websocket
            assert await echo(session, n=1) == {"n": 1}
            # Tried again, after a wait, until it connects.
            await eventually(lambda: len(server.ws_handshakes) > 1)
            assert not websocket.connected
            server.ws_refused = False
            await eventually(lambda: websocket.connected)
            assert await echo(session, n=2) == {"n": 2}

            session.core.push_retry_delay = 0.5
            server.ws_drop()
            await eventually(lambda: not websocket.connected)
            assert await echo(session, n=3) == {"n": 3}
            await eventually(lambda: websocket.connected)
            assert await echo(session, n=4) == {"n": 4}

        assert numbers(server.api_requests) == [1, 3]
        assert numbers(server.ws_requests) == [2, 4]
        path, headers = server.ws_handshakes[-1]
        assert path == "/ws/"
        assert headers["Authorization"] == encode_basic_auth(EMAIL, PASSWORD)
        assert headers["Sec-WebSocket-Protocol"] == "jmap"
        assert "Accept-Language" not in headers
        assert "No WebSocket connection to ws://127.0.0.1" in caplog.text
        assert "/ws/ closed, connecting again in 0.5s" in caplog.text

    asyncio.run(scenario())


def test_each_answer_comes_as_soon_as_it_is_done() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        finished: list[str] = []
        async with ws_session(server) as session:
            await eventually(lambda: session.core.websocket.connected)

            async def ask(name: str, sleep: float) -> None:
                assert await echo(session, name=name, sleep=sleep) == {
                    "name": name,
                    "sleep": sleep,
                }
                finished.append(name)

            _ = await asyncio.gather(ask("slow", 0.3), ask("fast", 0))

        assert finished == ["fast", "slow"]
        assert len(server.ws_requests) == 2
        assert not server.api_requests

    asyncio.run(scenario())


def test_a_request_refused_over_the_websocket_raises_the_servers_problem() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        async with ws_session(server) as session:
            websocket = session.core.websocket
            await eventually(lambda: websocket.connected)
            with pytest.raises(JMAPYRequestError) as refused:
                _ = await websocket.request(
                    {"using": ["urn:example:unknown"], "methodCalls": []}
                )

            # One that can't be read is still refused; and an answer that isn't
            # JMAP's isn't taken.
            def unreadable(request_id: str) -> JSON:
                return {"@type": "RequestError", "requestId": request_id, "status": "?"}

            server.ws_reply = unreadable
            with pytest.raises(JMAPYRequestError) as unknown:
                _ = await echo(session, n=1)

            def not_jmap(request_id: str) -> JSON:
                return {"@type": "Response", "requestId": request_id}

            server.ws_reply = not_jmap
            with pytest.raises(JMAPYResponseError, match="a JMAP response"):
                _ = await echo(session, n=2)

        assert (refused.value.status, refused.value.type) == (400, UNKNOWN_CAPABILITY)
        assert refused.value.url.startswith("ws://127.0.0.1")
        assert not isinstance(refused.value, JMAPYAuthenticationError)
        assert (unknown.value.status, unknown.value.type) == (400, None)
        assert not server.api_requests

    asyncio.run(scenario())


def test_a_request_whose_connection_closes_before_its_answer_fails() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        async with ws_session(server) as session:
            await eventually(lambda: session.core.websocket.connected)
            asking = asyncio.create_task(echo(session, sleep=5))
            await eventually(lambda: bool(server.ws_requests))
            server.ws_drop()
            with pytest.raises(JMAPYConnectionError) as dropped:
                _ = await asking

        # As one over HTTP would: the server may have carried it out.
        assert isinstance(dropped.value, ClientConnectionError)
        assert "may have carried out or not" in str(dropped.value)
        assert not server.api_requests

    asyncio.run(scenario())


def test_a_request_the_server_never_answers_waits_out_the_sessions_timeout(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def scenario() -> None:
        caplog.set_level(logging.WARNING, "jmapy.capability.core")
        server = FakeJMAPServer()
        server.ws_supports_push = False
        async with ws_session(server) as session:
            websocket = session.core.websocket
            await eventually(lambda: websocket.connected)
            session.timeout = ClientTimeout(total=0.2)

            # Refused without naming it, as Stalwart does a request it can't read.
            def nameless(_: str) -> JSON:
                return {"@type": "RequestError", "type": NOT_REQUEST, "status": 400}

            server.ws_reply = nameless
            with pytest.raises(
                TimeoutError, match=r"didn't answer request r1 in 0\.2s"
            ):
                _ = await echo(session, n=1)
            assert websocket.connected

        assert "refused a message without naming the request" in caplog.text
        assert "event source pushes in place" not in caplog.text

    asyncio.run(scenario())


def test_a_request_that_cant_be_sent_over_the_websocket_goes_over_http(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def closing(*_: object, **_kwargs: object) -> None:
        msg = "Cannot write to closing transport"
        raise ClientConnectionResetError(msg)

    async def scenario() -> None:
        server = FakeJMAPServer()
        async with ws_session(server) as session:
            await eventually(lambda: session.core.websocket.connected)
            monkeypatch.setattr(ClientWebSocketResponse, "send_json", closing)
            assert await echo(session, n=1) == {"n": 1}

        assert numbers(server.api_requests) == [1]
        assert not server.ws_requests

    asyncio.run(scenario())


def test_a_websocket_that_doesnt_speak_jmap_is_tried_again_once_it_changes(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def scenario() -> None:
        caplog.set_level(logging.WARNING, "jmapy.capability.core")
        server = FakeJMAPServer()
        server.ws_protocol = None
        async with ws_session(server, retry=0.01) as session:
            websocket = session.core.websocket
            await eventually(lambda: len(server.ws_handshakes) == 1)
            assert await echo(session, n=1) == {"n": 1}
            # A new session resource with the same WebSocket isn't a reason.
            server.session_state = "s2"
            assert await echo(session, n=2) == {"n": 2}
            await eventually(lambda: session.state == "s2")
            await asyncio.sleep(0.1)
            assert len(server.ws_handshakes) == 1
            assert not websocket.connected

            server.ws_protocol = "jmap"
            server.ws_path = "/v2/ws/"
            server.session_state = "s3"
            assert await echo(session, n=3) == {"n": 3}
            await eventually(lambda: websocket.connected)

        assert [path for path, _ in server.ws_handshakes] == ["/ws/", "/v2/ws/"]
        assert numbers(server.api_requests) == [1, 2, 3]
        assert "doesn't speak JMAP over WebSocket" in caplog.text

    asyncio.run(scenario())


def test_a_session_without_enable_ws_leaves_the_websocket_alone() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        async with (
            ws_session(server, enable_ws=False) as session,
            session.state_changes("Note") as changes,
        ):
            await eventually(lambda: server.streaming == 1)
            assert await echo(session, n=1) == {"n": 1}
            _ = server.add_note("a")
            assert (await anext(changes)).changed == {ACCOUNT: {"Note": "1"}}

        assert not server.ws_handshakes
        assert numbers(server.api_requests) == [1]

    asyncio.run(scenario())


@repeated
def test_a_new_accept_language_makes_the_websocket_again() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        async with ws_session(server, accept_language="de") as session:
            websocket = session.core.websocket
            await eventually(lambda: websocket.connected)
            slow = asyncio.create_task(echo(session, n=1, sleep=0.3))
            await eventually(lambda: bool(server.ws_requests))
            # Only the handshake gives it: over HTTP until it's made again, once
            # the request under way is answered.
            session.accept_language = "fr"
            assert await echo(session, n=2) == {"n": 2}
            assert await echo(session, n=3) == {"n": 3}
            assert await slow == {"n": 1, "sleep": 0.3}
            await eventually(
                lambda: len(server.ws_handshakes) == 2 and websocket.connected
            )
            assert await echo(session, n=4) == {"n": 4}

        languages = [h.get("Accept-Language") for _, h in server.ws_handshakes]
        assert languages == ["de", "fr"]
        assert numbers(server.ws_requests) == [1, 4]
        assert numbers(server.api_requests) == [2, 3]
        assert {h["Accept-Language"] for h in server.api_headers} == {"fr"}

    asyncio.run(scenario())


def test_the_websocket_pushes_in_place_of_the_event_source() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        async with (
            ws_session(server) as session,
            session.state_changes("Note") as notes,
        ):
            await eventually(lambda: enables(server) == [["Note"]])
            assert session.core.websocket.pushing
            assert session.core.is_pushed("Note")
            _ = server.add_note("a")
            assert (await anext(notes)).changed == {ACCOUNT: {"Note": "1"}}

            # Asked again, over the same connection, as more types are wanted.
            async with session.state_changes() as everything:
                await eventually(lambda: enables(server) == [["Note"], None])
                _ = server.add_note("b")
                assert (await anext(everything)).changed == {ACCOUNT: {"Note": "2"}}
                assert (await anext(notes)).changed == {ACCOUNT: {"Note": "2"}}
            await eventually(lambda: enables(server) == [["Note"], None, ["Note"]])

        sent = [m["@type"] for m in server.ws_received if isinstance(m, dict)]
        assert sent == [
            "WebSocketPushEnable",
            "WebSocketPushDisable",
            "WebSocketPushEnable",
            "WebSocketPushDisable",
            "WebSocketPushEnable",
        ]
        assert len(server.ws_handshakes) == 1
        assert not server.event_requests

    asyncio.run(scenario())


@repeated
def test_the_event_source_pushes_while_the_websocket_is_down() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        async with (
            ws_session(server) as session,
            session.state_changes("Note") as notes,
        ):
            websocket = session.core.websocket
            await eventually(lambda: bool(enables(server)))
            session.core.push_retry_delay = 0.5
            server.ws_drop()
            await eventually(
                lambda: session.core.push_connected and server.streaming == 1
            )
            assert not websocket.connected
            _ = server.add_note("a")
            assert (await anext(notes)).changed == {ACCOUNT: {"Note": "1"}}

            # Until it's made again.
            await eventually(lambda: websocket.pushing and server.streaming == 0)
            _ = server.add_note("b")
            assert (await anext(notes)).changed == {ACCOUNT: {"Note": "2"}}

        assert len(server.event_requests) == 1
        assert enables(server) == [["Note"], ["Note"]]

    asyncio.run(scenario())


@repeated
def test_changes_while_the_websocket_is_down_are_pushed_once_it_is_back() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        async with (
            ws_session(server, enable_sse=False) as session,
            session.state_changes("Note") as notes,
        ):
            websocket = session.core.websocket
            await eventually(lambda: bool(enables(server)))
            _ = server.add_note("a")
            assert (await anext(notes)).changed == {ACCOUNT: {"Note": "1"}}
            session.core.push_retry_delay = 0.3
            server.ws_drop()
            await eventually(lambda: not websocket.connected)
            assert not session.core.push_connected
            _ = server.add_note("b")
            # From the pushState of the last change it pushed.
            assert (await anext(notes)).changed == {ACCOUNT: {"Note": "2"}}

        last = cast("JSON", server.ws_received[-1])
        assert last == {
            "@type": "WebSocketPushEnable",
            "dataTypes": ["Note"],
            "pushState": "1",
        }

    asyncio.run(scenario())


@repeated
def test_types_wanted_again_after_the_websocket_is_made_again_are_pushed() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        async with ws_session(server) as session:
            websocket = session.core.websocket
            async with session.state_changes("Note"):
                await eventually(lambda: enables(server) == [["Note"]])
            # Nothing is wanted now, so the server goes on pushing those, over
            # the next connection too.
            server.ws_drop()
            await eventually(lambda: not websocket.connected)
            await eventually(lambda: enables(server) == [["Note"], ["Note"]])

            async with session.state_changes("Note") as notes:
                assert session.core.is_pushed("Note")
                _ = server.add_note("a")
                async with asyncio.timeout(5):
                    assert (await anext(notes)).changed == {ACCOUNT: {"Note": "1"}}

    asyncio.run(scenario())


@repeated
def test_a_repository_counts_on_the_websockets_pushes() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        _ = server.add_note("a")
        async with ws_session(server, enable_sse=False) as session:
            websocket = session.core.websocket
            repository = await session.add_repo(Note)
            await eventually(lambda: enables(server) == [["Note"]])
            assert [note.title for note in await repository.get_all()] == ["a"]
            assert not repository.need_sync
            _ = server.add_note("b")
            await eventually(lambda: repository.need_sync)
            assert len(await repository.get_all()) == 2

            # Unless it pushes, a read asks; and once it's back, as what it
            # pushed meanwhile was lost.
            session.core.push_retry_delay = 0.3
            server.ws_drop()
            await eventually(lambda: not websocket.connected)
            assert repository.need_sync
            await eventually(lambda: websocket.pushing)
            assert repository.need_sync
            assert len(await repository.get_all()) == 2
            assert not repository.need_sync

    asyncio.run(scenario())


@repeated
def test_a_websocket_that_refuses_to_push_a_type_leaves_pushes_to_the_event_source(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def scenario() -> None:
        caplog.set_level(logging.WARNING, "jmapy.capability.core")
        server = FakeJMAPServer()
        server.ws_push_types = {"Note"}
        async with (
            ws_session(server) as session,
            session.state_changes("Note", "Mailbox") as changes,
        ):
            websocket = session.core.websocket
            await eventually(lambda: server.streaming == 1)
            assert websocket.connected
            assert not websocket.pushing
            _ = server.add_note("a")
            assert (await anext(changes)).changed == {ACCOUNT: {"Note": "1"}}
            # Asked to stop, as it may push after all; and requests go over it.
            await eventually(
                lambda: server.ws_received[-1] == {"@type": "WebSocketPushDisable"}
            )
            assert await echo(session, n=1) == {"n": 1}

        assert server.event_requests[0]["types"] == "Mailbox,Note"
        assert numbers(server.ws_requests) == [1]
        assert "event source pushes in place of ws://" in caplog.text

    asyncio.run(scenario())


def test_a_websocket_that_doesnt_push_leaves_pushes_to_the_event_source() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        server.ws_supports_push = False
        async with (
            ws_session(server) as session,
            session.state_changes("Note") as notes,
        ):
            websocket = session.core.websocket
            await eventually(lambda: websocket.connected and server.streaming == 1)
            assert not websocket.pushing
            assert await echo(session, n=1) == {"n": 1}
            _ = server.add_note("a")
            assert (await anext(notes)).changed == {ACCOUNT: {"Note": "1"}}

        assert numbers(server.ws_requests) == [1]
        assert not enables(server)

    asyncio.run(scenario())


def test_the_websocket_follows_the_session_resource_to_a_new_url() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        async with ws_session(server) as session:
            websocket = session.core.websocket
            await eventually(lambda: websocket.connected)
            # Kept, through a change of the session resource that leaves it.
            server.session_state = "s2"
            assert await echo(session, n=1) == {"n": 1}
            await eventually(lambda: session.state == "s2")
            server.ws_path = "/v2/ws/"
            server.session_state = "s3"
            assert await echo(session, n=2) == {"n": 2}
            await eventually(
                lambda: len(server.ws_handshakes) == 2 and websocket.connected
            )
            assert await echo(session, n=3) == {"n": 3}

        assert [path for path, _ in server.ws_handshakes] == ["/ws/", "/v2/ws/"]
        assert numbers(server.ws_requests) == [1, 2, 3]
        assert not server.api_requests

    asyncio.run(scenario())


def test_messages_the_session_cant_use_are_left_alone(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def scenario() -> None:
        caplog.set_level(logging.WARNING, "jmapy.capability.core")
        server = FakeJMAPServer()
        async with (
            ws_session(server) as session,
            session.state_changes("Note") as notes,
        ):
            await eventually(lambda: bool(enables(server)))
            server.ws_send("not JSON")
            server.ws_send("[1, 2]")
            server.ws_send(b"\x00binary")
            server.ws_send(json.dumps({"@type": "Unknown"}))
            stray: JSON = {
                "@type": "Response",
                "requestId": "elsewhere",
                "methodResponses": [],
                "sessionState": "s1",
            }
            server.ws_send(json.dumps(stray))
            not_json = {"@type": "RequestError", "requestId": None, "type": NOT_JSON}
            server.ws_send(json.dumps(not_json))
            server.ws_send(json.dumps({"@type": "StateChange", "changed": "all"}))
            # One without a pushState is a change all the same.
            server.ws_send(state_change("5"))
            assert (await anext(notes)).changed == {ACCOUNT: {"Note": "5"}}
            assert await echo(session, n=1) == {"n": 1}

        assert "isn't JSON: not JSON" in caplog.text
        assert "isn't JSON: [1, 2]" in caplog.text
        assert "answered no request of this session" in caplog.text
        assert NOT_JSON in caplog.text
        assert "pushed a StateChange that can't be read" in caplog.text
        assert len(server.ws_handshakes) == 1

    asyncio.run(scenario())


def test_an_overwritten_capability_leaves_the_others() -> None:
    values = SessionResponse.model_validate(session_resource("https://example.com"))

    def overwritten(websocket: JSON) -> JMAPSession:
        return JMAPSession(
            BasicLogin(EMAIL, PASSWORD),
            values,
            NotesCapability,
            overwrite_session={"capabilities": {WEBSOCKET_URN: websocket}},
        )

    session = overwritten({"url": "wss://example.com/ws", "supportsPush": True})
    settings = session.core.websocket.settings
    assert settings is not None
    assert (settings.url, settings.supports_push) == ("wss://example.com/ws", True)
    assert session.supports(NOTES_URN)
    assert session.core.settings.max_calls_in_request == 16
    # One that can't be read is none.
    assert overwritten({"supportsPush": True}).core.websocket.settings is None
