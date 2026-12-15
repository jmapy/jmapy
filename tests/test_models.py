# Copyright (c) 2026 Nathan Zilora
# SPDX-License-Identifier: MIT

import asyncio
import hashlib
import uuid
from typing import TYPE_CHECKING, cast

import pytest
from pydantic import TypeAdapter, ValidationError

from jmapy.auth import BasicLogin, BearerLogin
from jmapy.capability.core import Core
from jmapy.capability.core.push import (
    EncryptionKeys,
    PushGetResponse,
    PushSetResponse,
    PushSubscription,
    make_device_id,
)
from jmapy.errors import CapabilityNotSupportedError, JMAPYMethodError, MethodError
from jmapy.models import SessionResponse
from jmapy.session import start_session
from tests.fakes import (
    NOTES_URN,
    TOKEN,
    FakeJMAPServer,
    NotesCapability,
    serve,
    session_resource,
)

if TYPE_CHECKING:
    from jmapy.session import JMAPSession


def test_a_basic_login_names_the_domain_of_its_address() -> None:
    assert BasicLogin("alice@mail.example.com", "pw").domain == "mail.example.com"


def test_a_bearer_login_names_no_domain() -> None:
    assert BearerLogin(TOKEN).domain is None


def test_a_bearer_login_signs_in_with_its_token() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        async with (
            serve(server) as endpoint,
            start_session(
                BearerLogin(TOKEN), NotesCapability, jmap_session_endpoint=endpoint
            ) as session,
        ):
            response = await session.execute(Core.echo({"hello": True}))

        assert response.expect_first() == {"hello": True}

    asyncio.run(scenario())


def test_session_urls_must_hold_their_variables() -> None:
    resource = session_resource("https://jmap.example.com")
    resource["downloadUrl"] = "https://jmap.example.com/download/{blobId}"

    with pytest.raises(ValidationError, match="Condition failed when validating"):
        _ = SessionResponse.model_validate(resource)


def test_method_errors_raise_with_their_details() -> None:
    error = MethodError("error", {"type": "forbidden", "description": "no"}, "c1")

    assert error.is_error() is True
    with pytest.raises(JMAPYMethodError, match=r"'c1': forbidden\. .*'no'"):
        error.raise_on_error()


def test_unsupported_capabilities_are_named_by_urn() -> None:
    capability = NotesCapability(cast("JMAPSession", object()))

    assert CapabilityNotSupportedError(capability).capability == NOTES_URN
    assert str(CapabilityNotSupportedError("urn:x")) == (
        "The server does not support the capability urn:x"
    )


def test_push_subscriptions_are_read_without_an_account() -> None:
    [everything] = PushSubscription.get().calls
    [some] = PushSubscription.get(["p1"], ["url"]).calls

    assert everything.method_name == "PushSubscription/get"
    assert everything.args == {"ids": None}
    assert some.args == {"ids": ["p1"], "properties": ["url"]}
    assert some.resp_cls is PushGetResponse[PushSubscription]


def test_push_subscriptions_are_created_updated_and_destroyed() -> None:
    subscription = PushSubscription(
        device_client_id="d1",
        url="https://push.example.com/1",
        keys=EncryptionKeys(p256dh="key", auth="secret"),
        types=["Note"],
    )

    [call] = PushSubscription.set(
        create={"k1": subscription},
        update={"p1": {PushSubscription.types: ["Mailbox"]}},
        destroy=["p2"],
    ).calls
    [destroy] = PushSubscription.set(destroy=["p3"]).calls

    assert call.args == {
        "create": {
            "k1": {
                "deviceClientId": "d1",
                "url": "https://push.example.com/1",
                "keys": {"p256dh": "key", "auth": "secret"},
                "types": ["Note"],
            }
        },
        "update": {"p1": {"types": ["Mailbox"]}},
        "destroy": ["p2"],
    }
    assert call.resp_cls is PushSetResponse[PushSubscription]
    assert destroy.args == {"destroy": ["p3"]}


def test_device_ids_hash_the_mac_address(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(uuid, "getnode", lambda: 0x0242AC110002)

    assert make_device_id() == (
        hashlib.sha256(b"\x02\x42\xac\x11\x00\x02jmapy").hexdigest()
    )


def test_push_subscriptions_from_the_server_may_leave_most_things_null() -> None:
    subscription = TypeAdapter(PushSubscription).validate_python(
        {
            "id": "p1",
            "deviceClientId": "d1",
            "url": "https://push.example.com/1",
            "keys": None,
            "verificationCode": None,
            "expires": None,
            "types": None,
        }
    )

    assert subscription.id == "p1"
    assert (subscription.keys, subscription.expires, subscription.types) == (
        None,
        None,
        None,
    )
