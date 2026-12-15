# Copyright (c) 2026 Nathan Zilora
# SPDX-License-Identifier: MIT

# pyright: reportUnannotatedClassAttribute=false
"""
Push subscriptions (RFC 8620, section 7.2), with which the server POSTs to a URL.

A program makes one with PushSubscription.set, giving the URL of an HTTP endpoint
of its own, and passes the body of each POST to that URL to the session's
receive_push. The first is a PushVerification, whose code receive_push sets on the
subscription, as the server needs before it pushes anything else. Then come
StateChanges, of the types the subscription names, which reach the session's
repositories as those from its event source do.

A subscription made with keys (PushKeys) has the server encrypt what it pushes
(RFC 8291). Keys need the cryptography package, which jmapy[crypto] installs.

A server with VAPID (RFC 9749) signs what it pushes, with the key the session
gives as vapid_key, for push services that take only pushes signed by a key they
were given. When the key changes, subscriptions made under the old one must be
made again: the session tells of it through push_key_changes. verify_vapid checks
the signature, for a program whose own endpoint the subscription's URL is.
"""

import base64
import secrets
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from hashlib import sha256
from typing import Annotated, Any, Literal, Self, override
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, TypeAdapter, ValidationError
from pydantic.alias_generators import to_camel

from jmapy.errors import JMAPYPushError
from jmapy.models import ID, UTCDate
from jmapy.orm.base import (
    DataType,
    DictReference,
    ListReference,
    MethodCall,
    MethodChain,
    NullDictReference,
    NullListReference,
    NullReference,
    Reference,
    ReferenceBase,
    _DataType,  # pyright: ignore[reportPrivateUsage]
    bind_arg,
)
from jmapy.orm.get import GettableData
from jmapy.orm.set import Patch, SetError, SettableData, resolve_update


def make_device_id(app: str = "jmapy") -> str:
    """
    Return a deviceClientId for `app` on this machine (RFC 8620, section 7.2).

    `app` names the program, best by a domain of its vendor ("app.example.com"), so
    that programs on one machine have ids of their own. The id is a hash of the
    machine's MAC address and `app`, the same on every run, so that a program finds
    the subscriptions it made before.
    """
    # A MAC address is 48 bits, which to_bytes() can't fit in its default 1 byte.
    machine_mac = uuid.getnode()
    return sha256(machine_mac.to_bytes(6) + app.encode()).hexdigest()


class StateChange(BaseModel):
    """
    The new states of types of data that changed (RFC 8620, section 7.1).

    `changed` maps each account to the types that changed in it, and each of those
    to its new state.
    """

    type: Literal["StateChange"] = Field(alias="@type")
    changed: dict[ID, dict[str, str]]


class PushVerification(BaseModel):
    """
    What the server pushes first to a new subscription (RFC 8620, section 7.2.2).

    It pushes nothing else until the subscription is set to `verification_code`.
    """

    type: Literal["PushVerification"] = Field(alias="@type")
    push_subscription_id: ID
    verification_code: str

    model_config = {"alias_generator": to_camel}


_PUSH = TypeAdapter[StateChange | PushVerification](
    Annotated[StateChange | PushVerification, Field(discriminator="type")]
)


class EncryptionKeys(_DataType):
    """
    The keys a subscription's pushes are encrypted to, as the server is given them.

    They are public: PushKeys.encryption_keys gives them, for keys of its own.
    """

    p256dh = Reference[Self, str](str)
    # The authentication secret, named as RFC 8620 does (section 7.2).
    auth = Reference[Self, str](str)


EncyptionKeys = EncryptionKeys
"""The name EncryptionKeys had before, misspelt."""

VAPID_URN = "urn:ietf:params:jmap:webpush-vapid"
"""The capability of a server that signs what it pushes with VAPID (RFC 9749)."""


class VapidSettings(BaseModel):
    """The session's VAPID capability (RFC 9749, section 3)."""

    application_server_key: str
    """
    The P-256 public key the server signs pushes with: uncompressed, in base64url,
    as push services and the Push API of browsers take it.
    """

    model_config = {"alias_generator": to_camel}


@dataclass(frozen=True, slots=True)
class PushKeyChange:
    """
    The server's VAPID key changed: make `subscriptions` again (RFC 9749, section 5).

    They were made under `old_key`, and the server now signs with `key` (None if it
    stopped signing). It destroys them once it stops signing with the old key,
    which it may go on doing for a while; a push service bound to the old key
    refuses pushes signed with the new one. So get a URL for `key` from the push
    service, make a subscription to it, and destroy these. The session counts on
    none of them any more (see CoreCapability.is_pushed).
    """

    old_key: str | None
    key: str | None
    subscriptions: frozenset[ID]


def _base64url(octets: bytes) -> str:
    return base64.urlsafe_b64encode(octets).rstrip(b"=").decode()


def _from_base64url(text: str) -> bytes:
    # With its padding or without, as RFC 4648 has it either way.
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


@dataclass(frozen=True, slots=True)
class PushKeys:
    """
    Keys for the server to encrypt a subscription's pushes to (RFC 8291).

    Make them with generate, make the subscription with `encryption_keys`, and give
    them to receive_push to read what the server pushes. A subscription keeps its
    keys for as long as it lasts, which can be longer than the program runs: store
    `private_key` and `auth`, and make the keys again from them. Keep them secret.

    Using them needs the cryptography package, which jmapy[crypto] installs.
    """

    private_key: str = field(repr=False)
    """The P-256 private key, its 32 octets in base64url."""
    auth: str = field(repr=False)
    """The authentication secret, its 16 octets in base64url."""

    @classmethod
    def generate(cls) -> Self:
        """Return new keys."""
        from jmapy.capability.core import webpush  # noqa: PLC0415  # jmapy[crypto]

        return cls(
            _base64url(webpush.generate_private_key()),
            _base64url(secrets.token_bytes(webpush.AUTH_SIZE)),
        )

    @property
    def encryption_keys(self) -> EncryptionKeys:
        """The keys to make a subscription with: the public key, and the secret."""
        from jmapy.capability.core import webpush  # noqa: PLC0415  # jmapy[crypto]

        public_key = webpush.public_key(_from_base64url(self.private_key))
        return EncryptionKeys(p256dh=_base64url(public_key), auth=self.auth)

    def decrypt(self, body: bytes) -> bytes:
        """
        Decrypt `body`, a push the server encrypted to these keys.

        Raise JMAPYPushError if it was encrypted to others, or isn't encrypted.
        """
        from jmapy.capability.core import webpush  # noqa: PLC0415  # jmapy[crypto]

        return webpush.decrypt(
            _from_base64url(self.private_key), _from_base64url(self.auth), body
        )


def verify_vapid(
    authorization: str,
    keys: str | Iterable[str | None] | None,
    audience: str,
    *,
    leeway: float = 60.0,
) -> str:
    """
    Check that a push to `audience` was signed by the server, with VAPID (RFC 8292).

    `authorization` is the push's Authorization header, "vapid t=..., k=...";
    `keys` are the server's keys, as session.vapid_key gives them, and
    `audience` is the subscription's URL. Return the key that signed it. Expiry
    is allowed `leeway` seconds either way, for the server's clock. A key of
    None, as a server that signs nothing has, is no key: it signed no push.

    Raise JMAPYPushError if it isn't signed with VAPID, by one of `keys`, for
    `audience`'s origin, and to expire within 24 hours. As the server changes keys
    (see push_key_changes), it may sign pushes to subscriptions made before with
    the old key for a while: give both until those are made again. This needs
    the cryptography package, which jmapy[crypto] installs.
    """
    from jmapy.capability.core import webpush  # noqa: PLC0415  # jmapy[crypto]

    given = [keys] if keys is None or isinstance(keys, str) else keys
    by_octets = {_from_base64url(key): key for key in given if key is not None}
    signer = webpush.verify_vapid(
        authorization, by_octets.keys(), _origin(audience), leeway
    )
    return by_octets[signer]


def _origin(url: str) -> str:
    """Return the origin of `url`, serialized as RFC 6454 has it (section 6.1)."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    port = parts.port
    default = {"http": 80, "https": 443}.get(parts.scheme)
    return f"{parts.scheme}://{host}" + ("" if port in {None, default} else f":{port}")


def read_push(
    body: bytes, keys: PushKeys | None = None
) -> StateChange | PushVerification:
    """
    Read `body`, what the server POSTed to a push subscription's URL.

    `keys` are the subscription's, which the server encrypted it to; without them,
    it is JSON. Raise JMAPYPushError if it can't be decrypted, or is neither a
    StateChange nor a PushVerification.
    """
    if keys is not None:
        body = keys.decrypt(body)
    try:
        return _PUSH.validate_json(body)
    except ValidationError as error:
        msg = "The push is neither a StateChange nor a PushVerification"
        raise JMAPYPushError(msg) from error


class PushGetResponse[T](_DataType):
    """The answer to a PushSubscription/get: unlike others, with no account or state."""

    list = ListReference[Self, T](T)
    not_found = ListReference[Self, ID](ID)


class PushSetResponse[T](_DataType):
    """The answer to a PushSubscription/set: unlike others, with no account or state."""

    created = NullDictReference[Self, ID, T](ID, T, default=None)
    updated = NullDictReference[Self, ID, T | None](ID, T | None, default=None)
    destroyed = NullListReference[Self, ID](ID, default=None)
    not_created = NullDictReference[Self, ID, SetError](ID, SetError, default=None)
    not_updated = NullDictReference[Self, ID, SetError](ID, SetError, default=None)
    not_destroyed = NullDictReference[Self, ID, SetError](ID, SetError, default=None)


class PushSubscription(GettableData, SettableData, DataType):  # pyright: ignore[reportUnsafeMultipleInheritance]
    """
    A URL the server POSTs pushes to (RFC 8620, section 7.2).

    It belongs to the login that made it, not to an account, so its methods take
    none. The server never gives its `url` or `keys` back.
    """

    device_client_id: Reference[Self, str] = Reference(str)
    url: Reference[Self, str] = Reference(str)
    # The rest may be null (RFC 8620, section 7.2). The server sets id and
    # verification_code, and may set expires, so a subscription is made without.
    keys: NullReference[Self, EncryptionKeys] = NullReference(
        EncryptionKeys, default=None
    )
    types: NullListReference[Self, str] = NullListReference(str, default=None)
    id: Reference[Self, ID] = Reference(ID, default=None)
    verification_code: NullReference[Self, str] = NullReference(str, default=None)
    expires: NullReference[Self, UTCDate] = NullReference(UTCDate, default=None)

    @override
    @classmethod
    def get(  # pyright: ignore[reportIncompatibleMethodOverride]
        cls,
        ids: Iterable[ID] | ReferenceBase[Any, list[ID]] | None = None,
        properties: Iterable[str | ReferenceBase[Self, Any]]
        | ListReference[Any, str]
        | None = None,
    ) -> MethodChain[PushGetResponse[Self]]:
        """
        Get the subscriptions with the ids `ids`, or every one.

        Those are only those the login made. A request for the `url` or `keys` is
        refused, as forbidden.
        """
        if isinstance(properties, Iterable):
            properties = [
                prop if isinstance(prop, str) else prop.attr_name for prop in properties
            ]

        return MethodChain[PushGetResponse[Self]](
            [
                MethodCall(
                    f"{cls.__name__}/get",
                    {
                        **bind_arg("ids", ids, keep_none=True),
                        **bind_arg("properties", properties),
                    },
                    cls.__new_call_id__(),
                    PushGetResponse[cls],
                    None,
                )
            ]
        )

    @override
    @classmethod
    def set(  # pyright: ignore[reportIncompatibleMethodOverride]
        cls,
        create: Mapping[ID, Self] | DictReference[Any, ID, Self] | None = None,
        update: Mapping[ID, Patch[Self]] | None = None,
        destroy: Iterable[ID] | ListReference[Any, ID] | None = None,
    ) -> MethodChain[PushSetResponse[Self]]:
        """
        Create, update and destroy subscriptions.

        The server pushes a PushVerification to each one created. An update may set
        its `verification_code`, as receive_push does, its `types`, or its
        `expires`, to keep it longer; its `url` and `keys` can't change.
        """
        resolved_updates = None if update is None else resolve_update(update)

        return MethodChain(
            [
                MethodCall(
                    f"{cls.__name__}/set",
                    {
                        **bind_arg("create", create),
                        **bind_arg("update", resolved_updates),
                        **bind_arg("destroy", destroy),
                    },
                    cls.__new_call_id__(),
                    PushSetResponse[cls],
                    None,
                )
            ]
        )
