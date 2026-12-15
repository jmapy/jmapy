# Copyright (c) 2026 Nathan Zilora
# SPDX-License-Identifier: MIT

import asyncio
import base64
import datetime as dt
import hashlib
import json
import sys
import uuid
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any, cast

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

import jmapy.capability.core
from jmapy.auth import BasicLogin
from jmapy.capability.core import Core, CoreCapability, webpush
from jmapy.capability.core.push import (
    EncryptionKeys,
    EncyptionKeys,
    PushGetResponse,
    PushKeys,
    PushSetResponse,
    PushSubscription,
    PushVerification,
    StateChange,
    make_device_id,
    read_push,
    verify_vapid,
)
from jmapy.errors import JMAPYPushError, MethodError
from jmapy.models import JMAPResponse, SessionResponse
from jmapy.orm.base import MethodCall, utc_date
from jmapy.session import JMAPSession
from tests.fakes import (
    ACCOUNT,
    EMAIL,
    JSON,
    PASSWORD,
    FakeJMAPServer,
    Note,
    NotesCapability,
    connected,
    encrypt_push,
    eventually,
    session_resource,
    state_change,
)


def from_base64url(text: str) -> bytes:
    """Decode base64url as the RFCs print it: wrapped, and without padding."""
    text = "".join(text.split())
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


# The example of RFC 8291, section 5: a push to the receiver's keys.
RFC_8291_KEYS = PushKeys(
    private_key="q1dXpw3UpT5VOmu_cf_v6ih07Aems3njxI-JWgLcM94",
    auth="BTBZMqHH6r4Tts7J_aSIgg",
)
RFC_8291_PUBLIC_KEY = (
    "BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcx"
    "aOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4"
)
RFC_8291_BODY = from_base64url(
    """
    DGv6ra1nlYgDCS1FRnbzlwAAEABBBP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27ml
    mlMoZIIgDll6e3vCYLocInmYWAmS6TlzAC8wEqKK6PBru3jl7A_yl95bQpu6cVPT
    pK4Mqgkf1CXztLVBSt2Ks3oZwbuwXPXLWyouBWLVWGNWQexSgSxsj_Qulcy4a-fN
    """
)


def test_keys_decrypt_the_example_of_rfc_8291() -> None:
    assert RFC_8291_KEYS.decrypt(RFC_8291_BODY) == (
        b"When I grow up, I want to be a watermelon"
    )
    assert RFC_8291_KEYS.encryption_keys.to_dict() == {
        "p256dh": RFC_8291_PUBLIC_KEY,
        "auth": "BTBZMqHH6r4Tts7J_aSIgg",
    }


def test_keys_keep_their_secrets_out_of_their_repr() -> None:
    assert repr(RFC_8291_KEYS) == "PushKeys()"


@pytest.mark.parametrize(
    ("ikm", "body"),
    [
        # RFC 8188, section 3.1: one record, and no key id.
        (
            "yqdlZ-tYemfogSmv7Ws5PQ",
            "I1BsxtFttlv3u_Oo94xnmwAAEAAA-NAVub2qFgBEuQKRapoZu-IxkIva3MEB1PD-ly8Thjg",
        ),
        # Section 3.2: records of 25 octets, the first of them padded.
        (
            "BO3ZVPxUlnLORbVGMpbT1Q",
            (
                "uNCkWiNYzKTnBN9ji3-qWAAAABkCYTHOG8chz_gnvgOqdGYovxyjuqRyJFjEDyoF"
                "1Fvkj6hQPdPHI51OEUKEpgz3SsLWIqS_uA"
            ),
        ),
    ],
)
def test_content_decrypts_as_rfc_8188_has_it(ikm: str, body: str) -> None:
    salt, record_size, _, records = webpush._header(from_base64url(body))  # pyright: ignore[reportPrivateUsage]  # noqa: SLF001

    plaintext = webpush._decode(from_base64url(ikm), salt, record_size, records)  # pyright: ignore[reportPrivateUsage]  # noqa: SLF001

    assert plaintext == b"I am the walrus"


def push_to(keys: PushKeys, message: JSON, record_size: int = 4096) -> bytes:
    """Encrypt `message` to `keys` as a server would."""
    public = keys.encryption_keys
    return encrypt_push(
        public.p256dh,
        public.auth,
        json.dumps(message).encode(),
        record_size=record_size,
    )


VERIFICATION: JSON = {
    "@type": "PushVerification",
    "pushSubscriptionId": "p1",
    "verificationCode": "c0de",
}


@pytest.mark.parametrize("record_size", [4096, 18, 40])
def test_new_keys_read_what_is_encrypted_to_them(record_size: int) -> None:
    keys = PushKeys.generate()
    # As stored and read back, with the padding base64 may have.
    stored = PushKeys(keys.private_key + "=", keys.auth + "==")

    message = read_push(push_to(keys, VERIFICATION, record_size=record_size), stored)

    assert isinstance(message, PushVerification)
    assert (message.push_subscription_id, message.verification_code) == ("p1", "c0de")
    assert len(from_base64url(keys.private_key)) == webpush.PRIVATE_KEY_SIZE
    assert len(from_base64url(keys.auth)) == webpush.AUTH_SIZE
    assert keys != PushKeys.generate()


def test_pushes_without_keys_are_plain_json() -> None:
    change = read_push(state_change("7").encode())
    verification = read_push(json.dumps(VERIFICATION).encode())

    assert change == StateChange.model_validate(
        {"@type": "StateChange", "changed": {ACCOUNT: {"Note": "7"}}}
    )
    assert isinstance(verification, PushVerification)
    assert verification.verification_code == "c0de"


def encrypted(keys: PushKeys, *padded: bytes, record_size: int = 4096) -> bytes:
    """Encrypt records to `keys` whose plaintext, padding and all, is `padded`."""
    public = keys.encryption_keys
    return encrypt_push(
        public.p256dh, public.auth, b"", record_size=record_size, padded=list(padded)
    )


SALT = bytes(16)


def unreadable(keys: PushKeys) -> list[tuple[bytes, str]]:
    """Return pushes that can't be read with `keys`, and what reading them says."""
    others = PushKeys.generate()
    return [
        (b"\x00" * 20, "too short"),
        # A key id of 65 octets, of which only 10 came.
        (SALT + (4096).to_bytes(4) + bytes([65]) + b"\x04" * 10, "too short"),
        (encrypted(keys, b"{}\x02", record_size=17), "invalid size 17"),
        (encrypted(keys), "no records"),
        (SALT + (4096).to_bytes(4) + bytes([65]) + b"\x01" * 65 + bytes(20), "key"),
        (SALT + (4096).to_bytes(4) + bytes([0]) + bytes(20), "key"),
        (push_to(others, VERIFICATION), "isn't encrypted to these keys"),
        # Cut short: the last record that came isn't marked as the last.
        (encrypted(keys, b"{}\x01"), "cut short"),
        (encrypted(keys, b"{\x02", b"}\x02", record_size=18), "cut short"),
        (encrypted(keys, b"{}\x00"), "cut short"),
        (encrypted(keys, b"\x00\x00\x00"), "cut short"),
        (encrypted(keys, b"[]\x02"), "neither a StateChange nor"),
        (encrypted(keys, b'{"@type": "Ping"}\x02'), "neither a StateChange nor"),
    ]


def test_pushes_that_cannot_be_read_raise() -> None:
    keys = PushKeys.generate()

    for body, says in unreadable(keys):
        with pytest.raises(JMAPYPushError, match=says):
            _ = read_push(body, keys)
    with pytest.raises(JMAPYPushError, match="neither a StateChange nor"):
        _ = read_push(RFC_8291_BODY)


def test_keys_need_the_crypto_extra(monkeypatch: pytest.MonkeyPatch) -> None:
    # As if cryptography weren't installed, and jmapy's module not yet imported.
    for name in [m for m in sys.modules if m.partition(".")[0] == "cryptography"]:
        monkeypatch.delitem(sys.modules, name)
    monkeypatch.setitem(sys.modules, "cryptography", None)
    monkeypatch.delitem(sys.modules, webpush.__name__)
    monkeypatch.delattr(jmapy.capability.core, "webpush")

    with pytest.raises(ImportError, match=r"install jmapy\[crypto\]"):
        _ = PushKeys.generate()
    with pytest.raises(ImportError, match=r"install jmapy\[crypto\]"):
        _ = RFC_8291_KEYS.encryption_keys
    with pytest.raises(ImportError, match=r"install jmapy\[crypto\]"):
        _ = verify_vapid("vapid t=a.b.c, k=BA", [], "https://push.example.com")


def test_device_ids_hash_the_mac_address_with_the_app(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(uuid, "getnode", lambda: 0x0242AC110002)

    assert make_device_id("app.example.com") == (
        hashlib.sha256(b"\x02\x42\xac\x11\x00\x02app.example.com").hexdigest()
    )


def test_the_old_name_of_the_encryption_keys_still_works() -> None:
    assert EncyptionKeys is EncryptionKeys


def test_push_subscriptions_are_core_types_read_by_their_properties() -> None:
    [call] = PushSubscription.get(properties=[PushSubscription.types, "expires"]).calls

    assert CoreCapability.DATA_TYPES[-1] is PushSubscription
    assert call.args == {"ids": None, "properties": ["types", "expires"]}


@asynccontextmanager
async def receiving(
    session: JMAPSession, keys: PushKeys | None = None
) -> AsyncGenerator[tuple[str, list[object]]]:
    """
    Run an endpoint for pushes, which gives each to `session` to act on.

    Give its URL, and what each push was: the message, or the error reading it.
    """
    received: list[object] = []

    async def push(request: web.Request) -> web.Response:
        try:
            received.append(await session.receive_push(await request.read(), keys))
        except JMAPYPushError as error:
            received.append(error)
            return web.Response(status=400)
        return web.Response(status=201)

    app = web.Application()
    _ = app.router.add_post("/push", push)
    async with TestServer(app, host="127.0.0.1") as http:
        yield str(http.make_url("/push")), received


def in_days(days: float) -> dt.datetime:
    """Return the time `days` from now, to the second as UTCDates have it."""
    now = dt.datetime.now(dt.UTC).replace(microsecond=0)
    return now + dt.timedelta(days=days)


def push_sets(server: FakeJMAPServer) -> list[JSON]:
    """Return the arguments of each PushSubscription/set that `server` was sent."""
    return [
        args
        for request in server.api_requests
        for name, args, _ in cast("list[tuple[str, JSON, str]]", request["methodCalls"])
        if name == "PushSubscription/set"
    ]


def subscription(url: str, keys: PushKeys | None = None) -> PushSubscription:
    made = PushSubscription(
        device_client_id=make_device_id("test.example.com"), url=url, types=["Note"]
    )
    if keys is not None:
        made.keys = keys.encryption_keys
    return made


def test_a_subscription_is_verified_and_then_pushes_changes_encrypted() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        keys = PushKeys.generate()
        async with connected(server) as session, receiving(session, keys) as pushed:
            url, received = pushed
            response = await session.execute(
                PushSubscription.set(create={"k1": subscription(url, keys)})
            )
            created = (response.expect_first().created or {})["k1"]
            await eventually(lambda: created.id in server.verified)
            _ = server.add_note("Groceries")
            await eventually(lambda: len(received) == 2)
            listed = (await session.execute(PushSubscription.get())).expect_first()
            expiry = cast("str", server.subscriptions[created.id]["expires"])
            await server.settle()

        verification, change = received
        assert isinstance(verification, PushVerification)
        assert verification.push_subscription_id == created.id
        assert change == StateChange.model_validate(
            {"@type": "StateChange", "changed": {ACCOUNT: {"Note": "1"}}}
        )
        assert created.expires == dt.datetime.fromisoformat(expiry)
        # Pushes are encrypted, and the server never gives the url or keys back.
        assert [
            (headers.get("Content-Encoding"), status)
            for _, headers, status in server.pushes
        ] == [("aes128gcm", 201)] * 2
        [listed_subscription] = listed.list
        assert listed_subscription.verification_code == f"code-{created.id}"
        assert listed_subscription.value_of(PushSubscription.url) is None
        assert listed.not_found == []
        # A request of push subscriptions uses only the core capability.
        assert server.api_requests[0]["using"] == [CoreCapability.URN]

    asyncio.run(scenario())


def test_a_verification_the_server_refuses_raises() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        async with connected(server) as session, receiving(session) as pushed:
            url, received = pushed
            response = await session.execute(
                PushSubscription.set(create={"k1": subscription(url)})
            )
            created = (response.expect_first().created or {})["k1"]
            await eventually(lambda: bool(received))
            forged = {**VERIFICATION, "pushSubscriptionId": created.id}
            with pytest.raises(JMAPYPushError, match="invalidProperties"):
                _ = await session.receive_push(json.dumps(forged).encode())
            with pytest.raises(JMAPYPushError, match="p404: notFound"):
                _ = await session.receive_push(
                    json.dumps({**forged, "pushSubscriptionId": "p404"}).encode()
                )

        # Without keys, the server pushes plain JSON.
        assert isinstance(received[0], PushVerification)
        assert "Content-Encoding" not in server.pushes[0][1]

    asyncio.run(scenario())


def test_subscriptions_are_kept_longer_and_destroyed() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        async with connected(server) as session, receiving(session) as (url, _):
            response = await session.execute(
                PushSubscription.set(create={"k1": subscription(url)})
            )
            created = (response.expect_first().created or {})["k1"]
            later = in_days(30)
            kept = (
                await session.execute(
                    PushSubscription.set(
                        update={created.id: {PushSubscription.expires: later}}
                    )
                )
            ).expect_first()
            expiry = cast("str", server.subscriptions[created.id]["expires"])
            gone = (
                await session.execute(PushSubscription.set(destroy=[created.id, "p9"]))
            ).expect_first()

        # The server keeps it for at most a week, as RFC 8620 lets it.
        assert {"update": {created.id: {"expires": utc_date(later)}}} in push_sets(
            server
        )
        [kept_until] = (kept.updated or {}).values()
        assert kept_until is not None
        assert kept_until.expires == dt.datetime.fromisoformat(expiry)
        assert dt.datetime.fromisoformat(expiry) < in_days(7.1)
        assert (kept.created, kept.destroyed, kept.not_updated) == (None, None, None)
        assert gone.destroyed == [created.id]
        assert (gone.not_destroyed or {})["p9"].type == "notFound"
        assert server.subscriptions == {}

    asyncio.run(scenario())


def test_push_subscription_methods_fail_as_their_kind_can() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        server.errors["PushSubscription/set"] = "requestTooLarge"
        async with connected(server) as session:
            too_large = (
                await session.execute(PushSubscription.set(destroy=["p1"]))
            ).get(PushSetResponse[PushSubscription])
            forbidden = (
                await session.execute(PushSubscription.get(properties=["url"]))
            ).get(PushGetResponse[PushSubscription])

        assert isinstance(too_large, MethodError)
        assert too_large.details["type"] == "requestTooLarge"
        assert isinstance(forbidden, MethodError)
        assert forbidden.details["type"] == "forbidden"

    asyncio.run(scenario())


def offline_session() -> JMAPSession:
    """Return a session that isn't entered, on a server nothing connects to."""
    values = SessionResponse.model_validate(
        session_resource("https://jmap.example.com")
    )
    return JMAPSession(BasicLogin(EMAIL, PASSWORD), values, NotesCapability)


def test_a_pushed_state_change_reaches_the_repository_of_its_type(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        session = offline_session()
        notes = await session.add_repo(Note)
        told: list[str] = []

        async def new_state(state: str) -> None:
            told.append(state)

        monkeypatch.setattr(notes, "new_state", new_state)

        for body in (
            state_change("7", account="a2"),
            state_change("8", data_type="Mailbox"),
            state_change("9"),
        ):
            change = await session.receive_push(body.encode())
            assert isinstance(change, StateChange)

        assert told == ["9"]

    asyncio.run(scenario())


def titles(notes: list[Note]) -> list[str]:
    return sorted(note.title for note in notes)


async def subscribe(session: JMAPSession, *urls: str) -> list[str]:
    """Make a subscription of Note to each of `urls`, and return their IDs."""
    response = await session.execute(
        PushSubscription.set(
            create={f"k{i}": subscription(url) for i, url in enumerate(urls)}
        )
    )
    made = response.expect_first().created or {}
    return [made[f"k{i}"].id for i in range(len(urls))]


def test_a_verified_subscription_keeps_repositories_current() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        server.push_refused = True
        _ = server.add_note("Before")
        async with connected(server) as session, receiving(session) as (url, _):
            notes = await session.add_repo(Note)
            assert titles(await notes.get_all()) == ["Before"]
            # Nothing pushes the notes' changes: every read asks for them.
            assert notes.need_sync
            _ = server.add_note("Meanwhile")

            _ = await subscribe(session, url)
            await eventually(lambda: session.core.is_pushed("Note"))

            # What changed before it pushed went unheard: the next read catches up.
            assert titles(await notes.get_all()) == ["Before", "Meanwhile"]
            asked = len(server.api_requests)
            assert titles(await notes.get_all()) == ["Before", "Meanwhile"]
            assert len(server.api_requests) == asked
            _ = server.add_note("Pushed")
            await eventually(lambda: notes.need_sync)
            assert titles(await notes.get_all()) == ["Before", "Meanwhile", "Pushed"]
            assert not session.core.push_connected
            assert not session.core.is_pushed("Mailbox")

    asyncio.run(scenario())


def test_what_a_subscription_is_changed_to_is_what_counts() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        server.push_refused = True
        async with connected(server) as session, receiving(session) as (url, _):
            core = session.core
            # Not renewing it, which would keep it longer itself.
            core.renew_push_subscriptions = False
            notes = await session.add_repo(Note)
            [made] = await subscribe(session, url)
            await eventually(lambda: core.is_pushed("Note"))
            _ = await notes.get_all()

            async def update(patch: dict[Any, object]) -> None:
                _ = (
                    await session.execute(PushSubscription.set(update={made: patch}))
                ).expect_first()

            # Kept until seconds from now, which the server takes as asked.
            await update({PushSubscription.expires: in_days(0.0001)})
            assert not core.is_pushed("Note")
            assert notes.need_sync
            # Kept a month: the server keeps it a week instead, and says so.
            await update({PushSubscription.expires: in_days(30)})
            assert core.is_pushed("Note")
            assert not notes.need_sync
            core.push_expiry_margin = 8 * 24 * 60 * 60
            assert not core.is_pushed("Note")
            core.push_expiry_margin = 60

            await update({PushSubscription.types: ["Mailbox"]})
            assert (core.is_pushed("Note"), core.is_pushed("Mailbox")) == (False, True)
            _ = await notes.get_all()
            _ = server.add_note("Unheard")
            # Pushing every type, from now on: the notes catch up first.
            await update({PushSubscription.types: None})
            assert core.is_pushed("Note")
            assert notes.need_sync
            assert titles(await notes.get_all()) == ["Unheard"]
            assert not notes.need_sync

            _ = await session.execute(PushSubscription.set(destroy=[made]))
            assert not core.is_pushed("Note")

    asyncio.run(scenario())


def test_a_session_counts_on_a_subscription_verified_before() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        server.push_refused = True
        async with connected(server) as first, receiving(first) as (url, _):
            # The second goes nowhere: it is never verified.
            verified, unverified = await subscribe(
                first, url, url.replace("/push", "/nowhere")
            )
            await eventually(lambda: first.core.is_pushed("Note"))
            async with connected(server) as second:
                notes = await second.add_repo(Note)
                assert not second.core.is_pushed("Note")

                assert await second.use_push_subscription(verified)
                assert second.core.is_pushed("Note")
                _ = await notes.get_all()
                assert not notes.need_sync
                assert not await second.use_push_subscription(unverified)
                assert not await second.use_push_subscription("p404")
                # Keeping one it doesn't count on longer changes nothing.
                _ = await second.execute(
                    PushSubscription.set(
                        update={unverified: {PushSubscription.expires: in_days(1)}}
                    )
                )
                assert second.core.is_pushed("Note")

                # Gone, which it learns when it asks again.
                _ = await first.execute(PushSubscription.set(destroy=[verified]))
                assert not await second.use_push_subscription(verified)
                assert not second.core.is_pushed("Note")

    asyncio.run(scenario())


def answer(*responses: list[object]) -> JMAPResponse:
    return JMAPResponse.model_validate(
        {"methodResponses": responses, "sessionState": "s1"}
    )


def test_changes_to_a_subscription_that_cannot_be_read_stop_it_counting() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        server.push_refused = True
        async with connected(server) as session, receiving(session) as (url, _):
            core = session.core
            [made] = await subscribe(session, url)
            await eventually(lambda: core.is_pushed("Note"))

            # Updated with arguments by reference, which it can't read.
            by_reference = MethodCall(
                "PushSubscription/set",
                {"#update": {"resultOf": "c0", "name": "Core/echo", "path": "/u"}},
                "c1",
                PushSetResponse[PushSubscription],
                None,
            )
            core.note_push_changes(
                [by_reference],
                answer(["PushSubscription/set", {"updated": {made: None}}, "c1"]),
                None,
            )
            assert not core.is_pushed("Note")

            assert await session.use_push_subscription(made)
            never = PushSubscription.set(
                update={made: {PushSubscription.expires: None}}
            )
            [call] = never.calls
            # Failed, and others' calls: nothing changes.
            core.note_push_changes(
                [*Core.echo({}).calls, call],
                answer(
                    ["Core/echo", {}, Core.echo({}).calls[0].call_id],
                    ["error", {"type": "serverFail"}, call.call_id],
                ),
                None,
            )
            # Then one the server took as asked: it never expires.
            core.note_push_changes(
                [call],
                answer(
                    ["PushSubscription/set", {"updated": {made: None}}, call.call_id]
                ),
                None,
            )
            core.push_expiry_margin = 365 * 24 * 60 * 60
            assert core.is_pushed("Note")
            # A value it can't read may be anything.
            odd = PushSubscription.set(update={made: {PushSubscription.types: "Note"}})
            core.note_push_changes(
                odd.calls,
                answer(
                    [
                        "PushSubscription/set",
                        {"updated": {made: None}},
                        odd.calls[0].call_id,
                    ]
                ),
                None,
            )
            assert not core.is_pushed("Note")

            # An answer it can't read may have destroyed any.
            assert await session.use_push_subscription(made)
            core.note_push_changes(
                [call],
                answer(["PushSubscription/set", {"destroyed": made}, call.call_id]),
                None,
            )
            assert not core.is_pushed("Note")

    asyncio.run(scenario())


def renewals(server: FakeJMAPServer) -> list[dict[str, str]]:
    """Return the expiry each renewal sent to `server` asked, by subscription."""
    updates = [
        cast("dict[str, JSON]", args.get("update", {})) for args in push_sets(server)
    ]
    return [
        {i: cast("str", patch["expires"]) for i, patch in update.items()}
        for update in updates
        if update and all(set(patch) == {"expires"} for patch in update.values())
    ]


@asynccontextmanager
async def briefly_subscribed(
    server: FakeJMAPServer, *, renew: bool = True
) -> AsyncGenerator[tuple[JMAPSession, str, str]]:
    """
    Enter a session on `server` with a verified subscription of Note.

    It lasts half a second, unless renewed. Give the session, the subscription's
    ID, and its URL.
    """
    server.push_refused = True
    server.push_lifetime = dt.timedelta(seconds=0.5)
    async with connected(server) as session, receiving(session) as (url, _):
        # So that it counts until it expires: it is half a second long.
        session.core.push_expiry_margin = 0
        session.core.renew_push_subscriptions = renew
        [made] = await subscribe(session, url)
        await eventually(lambda: session.core.is_pushed("Note"))
        yield session, made, url


def test_subscriptions_are_renewed_before_they_expire() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        async with briefly_subscribed(server) as (session, made, _):
            notes = await session.add_repo(Note)
            _ = await notes.get_all()
            first = dt.datetime.fromisoformat(
                cast("str", server.subscriptions[made]["expires"])
            )
            await eventually(
                lambda: dt.datetime.now(dt.UTC) > first + dt.timedelta(seconds=0.3)
            )

            # Past when it was to expire, it still pushes, and counts.
            assert session.core.renew_push_subscriptions
            assert session.core.is_pushed("Note")
            _ = server.add_note("Pushed")
            await eventually(lambda: notes.need_sync)

        asked = renewals(server)
        assert len(asked) >= 2
        for renewal in asked:
            [(renewed, until)] = renewal.items()
            assert renewed == made
            # For a week, which the server cut short.
            assert in_days(6.9) < dt.datetime.fromisoformat(until) < in_days(7.1)

    asyncio.run(scenario())


def test_renewing_can_be_turned_off_and_on() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        async with briefly_subscribed(server, renew=False) as (session, made, url):
            core = session.core
            await eventually(lambda: not core.is_pushed("Note"))
            assert renewals(server) == []
            [again] = await subscribe(session, url)
            await eventually(lambda: core.is_pushed("Note"))

            core.renew_push_subscriptions = True
            await eventually(lambda: bool(renewals(server)))
            await asyncio.sleep(0.05)

        # Not the one that expired: it is too late for that.
        assert [list(renewal) for renewal in renewals(server)] == [[again]]
        assert made != again

    asyncio.run(scenario())


def test_a_subscription_the_server_will_not_keep_longer_is_left_to_expire(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        server.push_renewable = False
        async with briefly_subscribed(server) as (session, made, _):
            await eventually(lambda: bool(renewals(server)))
            await eventually(lambda: not session.core.is_pushed("Note"))

        assert len(renewals(server)) == 1
        assert f"won't keep push subscription {made} longer" in caplog.text

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("refusal", "counts"), [("notFound", False), ("forbidden", True)]
)
def test_a_refused_renewal_is_not_tried_again(
    caplog: pytest.LogCaptureFixture, refusal: str, *, counts: bool
) -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        async with briefly_subscribed(server) as (session, made, _):
            server.refuse_renewals = refusal
            await eventually(lambda: made in caplog.text)
            # One that is gone pushes nothing more; another, until it expires.
            assert session.core.is_pushed("Note") is counts
            await eventually(lambda: not session.core.is_pushed("Note"))

        assert len(renewals(server)) == 1

    asyncio.run(scenario())


def test_a_renewal_that_fails_is_tried_again(caplog: pytest.LogCaptureFixture) -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        async with briefly_subscribed(server) as (session, made, _):
            session.core.push_retry_delay = 0.01
            first = cast("str", server.subscriptions[made]["expires"])
            server.errors["PushSubscription/set"] = "serverFail"
            await eventually(lambda: "Couldn't renew" in caplog.text)
            del server.errors["PushSubscription/set"]
            await eventually(
                lambda: cast("str", server.subscriptions[made]["expires"]) != first
            )
            assert session.core.is_pushed("Note")

        assert len(renewals(server)) >= 2

    asyncio.run(scenario())
