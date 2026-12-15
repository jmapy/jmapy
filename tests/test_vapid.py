# Copyright (c) 2026 Nathan Zilora
# SPDX-License-Identifier: MIT

"""VAPID for JMAP Web Push (RFC 9749), and its signatures (RFC 8292)."""

import asyncio
import datetime as dt
import logging
import time
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from cryptography.hazmat.primitives.asymmetric import ec

from jmapy.capability.core import Core
from jmapy.capability.core.push import (
    PushKeyChange,
    PushSubscription,
    PushVerification,
    StateChange,
    make_device_id,
    verify_vapid,
)
from jmapy.errors import JMAPYPushError
from jmapy.models import JMAPResponse
from jmapy.session import JMAPSession
from tests.fakes import (
    FakeJMAPServer,
    Note,
    base64url,
    connected,
    eventually,
    vapid_authorization,
    vapid_public_key,
)

URL = "https://push.example.com/v1/abc"

repeated = pytest.mark.repeat(5)
"""
For tests whose pushes race requests over real connections: each run of the suite
runs them several times, so that one passing by luck of timing shows.
"""


def new_key() -> ec.EllipticCurvePrivateKey:
    return ec.generate_private_key(ec.SECP256R1())


KEY = new_key()
PUBLIC = vapid_public_key(KEY)


def test_a_push_signed_with_a_key_given_is_verified() -> None:
    other = vapid_public_key(new_key())
    plain = vapid_authorization(KEY, URL)
    token = plain.removeprefix("vapid t=").partition(",")[0]
    # Quoted, with another parameter, which is ignored, and the scheme in capitals.
    odd = f'VAPID t="{token}", x=1, k={PUBLIC}=='

    assert verify_vapid(plain, PUBLIC, URL) == PUBLIC
    assert verify_vapid(plain, [other, PUBLIC], "https://push.example.com:443/") == (
        PUBLIC
    )
    # With the key of a server that had none before, as a PushKeyChange gives it.
    assert verify_vapid(plain, [PUBLIC, None], URL) == PUBLIC
    assert verify_vapid(odd, [PUBLIC], URL) == PUBLIC
    # An origin of an IPv6 address has it in brackets, and a port not the default.
    local = "http://[::1]:8080/push"
    assert verify_vapid(vapid_authorization(KEY, local), PUBLIC, local) == PUBLIC
    # Expired a moment ago, by its clock, which may be ahead of the server's.
    assert verify_vapid(
        vapid_authorization(KEY, URL, claims={"exp": int(time.time()) - 30}),
        PUBLIC,
        URL,
    )


def signed(claims: dict[str, object] | None = None, **header: object) -> str:
    """Return the token of a push to URL, signed by KEY with `claims` changed."""
    authorization = vapid_authorization(KEY, URL, claims=claims, header=header)
    return authorization.removeprefix("vapid t=").partition(",")[0]


def refused() -> list[tuple[str, str, str]]:
    """Return VAPID headers of pushes to URL with KEY's, and why each is refused."""
    token = signed()
    header, claims, signature = token.split(".")
    not_a_point = base64url(b"\x04" + bytes(64))
    tampered = signed({"aud": "https://elsewhere.example.com"}).split(".")[1]
    return [
        ("", PUBLIC, "has no t and k"),
        (f"Bearer {token}", PUBLIC, "has no t and k"),
        (f"vapid k={PUBLIC}", PUBLIC, "has no t and k"),
        (f"vapid t={token}, k=a", PUBLIC, "isn't base64url"),
        (vapid_authorization(new_key(), URL), PUBLIC, "a key other than"),
        (f"vapid t={header}.{claims}, k={PUBLIC}", PUBLIC, "isn't a JWT"),
        (f"vapid t=e30.bm90IEpTT04.{signature}, k={PUBLIC}", PUBLIC, "isn't a JWT"),
        (f"vapid t=e30.W10.{signature}, k={PUBLIC}", PUBLIC, "isn't a JWT"),
        (f"vapid t={signed(alg='HS256')}, k={PUBLIC}", PUBLIC, "ES256: 'HS256'"),
        (f"vapid t={header}.{claims}.AAAA, k={PUBLIC}", PUBLIC, "isn't an ES256"),
        (f"vapid t={header}.{claims}.AAAA, k={not_a_point}", not_a_point, "P-256"),
        (f"vapid t={header}.{tampered}.{signature}, k={PUBLIC}", PUBLIC, "forged"),
        (
            f"vapid t={signed({'aud': 'https://push.example.com:8443'})}, k={PUBLIC}",
            PUBLIC,
            "is for 'https://push.example.com:8443', not https://push.example.com",
        ),
        (f"vapid t={signed({'exp': None})}, k={PUBLIC}", PUBLIC, "has no expiry"),
        (f"vapid t={signed({'exp': True})}, k={PUBLIC}", PUBLIC, "has no expiry"),
        (
            f"vapid t={signed({'exp': int(time.time()) - 120})}, k={PUBLIC}",
            PUBLIC,
            "has expired",
        ),
        (
            f"vapid t={signed({'exp': int(time.time()) + 25 * 3600})}, k={PUBLIC}",
            PUBLIC,
            "more than 24 hours",
        ),
    ]


def test_a_push_not_signed_as_vapid_has_it_is_refused() -> None:
    for authorization, keys, says in refused():
        with pytest.raises(JMAPYPushError, match=says):
            _ = verify_vapid(authorization, keys, URL)
    # No key signed it, if the server has none: session.vapid_key is None then.
    for no_key in (None, [None], []):
        with pytest.raises(JMAPYPushError, match="a key other than"):
            _ = verify_vapid(vapid_authorization(KEY, URL), no_key, URL)


def test_the_session_gives_the_servers_vapid_key() -> None:
    async def scenario() -> None:
        async with connected(FakeJMAPServer()) as session:
            assert session.vapid_key is None
        server = FakeJMAPServer()
        server.vapid_key = KEY
        async with connected(server) as session:
            assert session.vapid_key == PUBLIC

    asyncio.run(scenario())


@asynccontextmanager
async def push_service(
    session: JMAPSession, accepted: list[str]
) -> AsyncGenerator[tuple[str, list[object]]]:
    """
    Run an endpoint that takes only pushes signed by `accepted`, as push services do.

    It gives those to `session`, and answers others 403 (RFC 8292, section 4.2).
    Give its URL, and what each push it took was.
    """
    received: list[object] = []
    url = ""

    async def push(request: web.Request) -> web.Response:
        try:
            _ = verify_vapid(request.headers.get("Authorization", ""), accepted, url)
        except JMAPYPushError:
            return web.Response(status=403)
        received.append(await session.receive_push(await request.read()))
        return web.Response(status=201)

    app = web.Application()
    _ = app.router.add_post("/push", push)
    async with TestServer(app, host="127.0.0.1") as http:
        url = str(http.make_url("/push"))
        yield url, received


async def subscribe(session: JMAPSession, url: str) -> str:
    """Make a subscription of Note to `url`, and return its ID."""
    response = await session.execute(
        PushSubscription.set(
            create={
                "k": PushSubscription(
                    device_client_id=make_device_id("test.example.com"),
                    url=url,
                    types=["Note"],
                )
            }
        )
    )
    return (response.expect_first().created or {})["k"].id


def statuses(server: FakeJMAPServer) -> list[int | str]:
    return [status for _, _, status in server.pushes]


@repeated
def test_subscriptions_are_made_again_when_the_key_changes(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        server.vapid_key = KEY
        server.push_refused = True
        accepted = [PUBLIC]
        async with (
            connected(server) as session,
            push_service(session, accepted) as (url, received),
            session.push_key_changes() as changes,
        ):
            made = await subscribe(session, url)
            await eventually(lambda: session.core.is_pushed("Note"))
            notes = await session.add_repo(Note)
            _ = await notes.get_all()

            server.rotate_vapid_key()
            # Its last push, signed with the old key, which the endpoint takes.
            await eventually(lambda: len(received) == 2)
            # Until the session resource is fetched again, it can't know.
            assert session.core.is_pushed("Note")
            _ = await session.execute(Core.echo({"n": 1}))
            change = await anext(changes)

            assert change == PushKeyChange(PUBLIC, session.vapid_key, frozenset({made}))
            assert session.vapid_key is not None
            assert session.vapid_key != PUBLIC
            # Nothing pushes the notes' changes now: they're read again.
            assert not session.core.is_pushed("Note")
            assert notes.need_sync

            # Made again with the new key, to a URL that takes it.
            accepted.append(session.vapid_key)
            again = await subscribe(session, url)
            await eventually(lambda: session.core.is_pushed("Note"))

        verification, last = received[0], received[1]
        assert isinstance(verification, PushVerification)
        assert isinstance(last, StateChange)
        assert made not in server.subscriptions
        assert again in server.subscriptions
        assert statuses(server) == [201, 201, 201]
        assert f"push subscriptions {made} again" in caplog.text

    caplog.set_level(logging.WARNING)
    asyncio.run(scenario())


@repeated
def test_a_subscription_made_as_the_key_changes_is_made_again() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        server.vapid_key = KEY
        server.push_refused = True
        async with (
            connected(server) as session,
            push_service(session, [PUBLIC]) as (url, received),
            session.push_key_changes() as changes,
        ):
            # The key changes after the session read it, as the subscription is made.
            server.rotate_vapid_key()
            made = await subscribe(session, url)
            change = await anext(changes)
            await server.settle()

        assert change.subscriptions == {made}
        assert (change.old_key, change.key) == (PUBLIC, session.vapid_key)
        # Signed with the new key, its verification never reached the session.
        assert statuses(server) == [403]
        assert received == []
        assert made not in server.verified

    asyncio.run(scenario())


@repeated
def test_subscriptions_of_the_old_key_may_go_on_for_a_while() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        server.vapid_key = KEY
        server.push_refused = True
        async with (
            connected(server) as session,
            push_service(session, [PUBLIC]) as (url, received),
            session.push_key_changes() as changes,
        ):
            made = await subscribe(session, url)
            await eventually(lambda: session.core.is_pushed("Note"))
            server.rotate_vapid_key(keep_old=True)
            _ = await session.execute(Core.echo({"n": 1}))
            change = await anext(changes)
            # It still pushes, signed with the old key.
            _ = server.add_note("Pushed")
            await eventually(lambda: len(received) == 2)
            new_key = session.vapid_key

        assert change.subscriptions == {made}
        assert new_key is not None
        authorization = server.pushes[-1][1]["Authorization"]
        assert verify_vapid(authorization, [new_key, PUBLIC], url) == PUBLIC

    asyncio.run(scenario())


def answer(*responses: list[object]) -> JMAPResponse:
    return JMAPResponse.model_validate(
        {"methodResponses": responses, "sessionState": "s1"}
    )


def test_subscriptions_made_as_a_request_went_are_told_of_at_once() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        server.vapid_key = KEY
        async with connected(server) as session, session.push_key_changes() as changes:
            core = session.core
            made = PushSubscription.set(create={})
            [call] = made.calls
            later = dt.datetime.now(dt.UTC) + dt.timedelta(days=1)
            # Under the key the session has: nothing to tell.
            core.note_push_changes(
                [call],
                answer(
                    [
                        "PushSubscription/set",
                        {"created": {"k": {"id": "p8", "expires": later.isoformat()}}},
                        call.call_id,
                    ]
                ),
                PUBLIC,
            )
            # Sent as the server had another key, which the session has since read.
            core.note_push_changes(
                [call],
                answer(
                    [
                        "PushSubscription/set",
                        {"created": {"k": {"id": "p9"}}},
                        call.call_id,
                    ]
                ),
                "old",
            )
            change = await anext(changes)
            # The first, under the key the session has, wasn't told of. Destroyed, it
            # is no more to tell of, when it is verified or the key changes.
            core.note_push_changes(
                [call],
                answer(["PushSubscription/set", {"destroyed": ["p8"]}, call.call_id]),
                PUBLIC,
            )

        assert change == PushKeyChange("old", PUBLIC, frozenset({"p9"}))
        assert core.subscriptions._unverified == {}  # pyright: ignore[reportPrivateUsage]  # noqa: SLF001

    asyncio.run(scenario())


def test_subscriptions_made_long_ago_are_forgotten_unverified() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        server.vapid_key = KEY
        async with connected(server) as session:
            core = session.core
            [call] = PushSubscription.set(create={}).calls
            past = dt.datetime.now(dt.UTC) - dt.timedelta(days=1)
            for result in [
                {"created": {"k": {"id": "p1", "expires": past.isoformat()}}},
                {},
            ]:
                core.note_push_changes(
                    [call],
                    answer(["PushSubscription/set", result, call.call_id]),
                    PUBLIC,
                )

        assert core.subscriptions._unverified == {}  # pyright: ignore[reportPrivateUsage]  # noqa: SLF001

    asyncio.run(scenario())


@repeated
def test_key_changes_end_when_the_session_stops() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        server.vapid_key = KEY
        async with connected(server) as session:
            changing = session.push_key_changes()
            changes = await changing.__aenter__()
            # A session resource that changes otherwise changes no key.
            server.session_state = "s2"
            _ = await session.execute(Core.echo({"n": 1}))
            waiting = asyncio.ensure_future(anext(changes))
            await asyncio.sleep(0)
            assert not waiting.done()
        with pytest.raises(StopAsyncIteration):
            _ = await waiting
        _ = await changing.__aexit__(None, None, None)
        assert session.core.subscriptions._key_watchers == []  # pyright: ignore[reportPrivateUsage]  # noqa: SLF001

    asyncio.run(scenario())
