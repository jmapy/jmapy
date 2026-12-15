# Copyright (c) 2026 Nathan Zilora
# SPDX-License-Identifier: MIT

"""
Offline stand-ins for what jmapy talks to.

`FakeJMAPServer` is a small in-memory JMAP server that tests run on 127.0.0.1
with `serve`, so jmapy's own HTTP, auth and push code runs against it; it POSTs to
push subscriptions as well, encrypted with `encrypt_push`. The other
fakes replace single seams that a local server can't stand in for: DNS for the
SRV lookup, the HTTPS fetch of the session resource that `start_session`
makes, and aiosse's EventSource for push scenarios that need exact timing.
"""

import asyncio
import base64
import binascii
import datetime as dt
import hashlib
import json
import os
import time
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from functools import partial
from typing import Any, ClassVar, Self, cast, override
from urllib.parse import parse_qsl, quote_plus, urlencode, urlsplit

import dns.flags
import dns.message
import dns.rrset
from aiohttp import (
    ClientConnectionError,
    ClientError,
    ClientSession,
    WSMsgType,
    encode_basic_auth,
    web,
)
from aiohttp.client_middlewares import ClientMiddlewareType
from aiohttp.test_utils import TestServer
from aiohttp.typedefs import Handler
from aiosse import MessageEvent
from aiosse.source import DisconnectionError
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from multidict import MultiDict
from pydantic import BaseModel
from pydantic.alias_generators import to_camel

from jmapy.auth import BasicLogin
from jmapy.capability.base import CapabilityType
from jmapy.capability.blob.blob import BLOB_URN
from jmapy.capability.core import CoreCapability
from jmapy.capability.core.push import VAPID_URN
from jmapy.capability.core.websocket import WEBSOCKET_URN
from jmapy.capability.principals import PRINCIPALS_OWNER_URN, PRINCIPALS_URN
from jmapy.orm.base import DataType, Reference, utc_date
from jmapy.orm.query import QueryableData
from jmapy.orm.set import SettableData
from jmapy.repository import CachableDataType
from jmapy.session import JMAPSession, start_session

CORE_URN = CoreCapability.URN
NOTES_URN = "urn:example:notes"
UNKNOWN_CAPABILITY = "urn:ietf:params:jmap:error:unknownCapability"
NOT_JSON = "urn:ietf:params:jmap:error:notJSON"
NOT_REQUEST = "urn:ietf:params:jmap:error:notRequest"
ACCOUNT = "a1"
EMAIL = "alice@example.com"
PASSWORD = "hunter2"  # noqa: S105
TOKEN = "s3cret-token"  # noqa: S105
"""A bearer token the server takes in place of the password."""
OAUTH_CLIENT = "notes app"
OAUTH_SECRET = "s3cr:t/+ &="  # noqa: S105
"""The secret of OAUTH_CLIENT, which changes when it is form-encoded, as its ID does."""
DEVICE_CODE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"

CORE_SETTINGS = {
    "maxSizeUpload": 50_000_000,
    "maxConcurrentUpload": 4,
    "maxSizeRequest": 10_000_000,
    "maxConcurrentRequests": 4,
    "maxCallsInRequest": 16,
    "maxObjectsInGet": 500,
    "maxObjectsInSet": 500,
    "collationAlgorithms": ["i;ascii-casemap"],
}

BLOB_SETTINGS = {
    "maxSizeBlobSet": 1_000_000,
    "maxDataSources": 64,
    "supportedTypeNames": ["Note"],
    "supportedDigestAlgorithms": ["sha", "sha-256"],
}
"""The account's settings of the blob extension (RFC 9404), with FakeJMAPServer.blob."""
DIGESTS = {"sha": "sha1", "sha-256": "sha256"}
"""The digest algorithms of Blob/get, by their names in hashlib."""

type JSON = dict[str, Any]


class Note(CachableDataType, QueryableData, SettableData, DataType):  # pyright: ignore[reportUnsafeMultipleInheritance]
    """The data type of the fake server's notes capability."""

    id: Reference[Self, str] = Reference[Self, str](str, init=False)  # pyright: ignore[reportIncompatibleVariableOverride]
    title: Reference[Self, str] = Reference[Self, str](str)


class NotesSettings(BaseModel):
    max_notes: int

    model_config = {"alias_generator": to_camel}  # pyright: ignore[reportUnannotatedClassAttribute]


class NotesAccountSettings(BaseModel):
    can_share: bool

    model_config = {"alias_generator": to_camel}  # pyright: ignore[reportUnannotatedClassAttribute]


class NotesCapability(CapabilityType[JMAPSession, NotesSettings, NotesAccountSettings]):
    URN: ClassVar[str] = NOTES_URN
    DATA_TYPES: ClassVar[tuple[type[Note]]] = (Note,)  # pyright: ignore[reportIncompatibleVariableOverride]
    SessionInformation: ClassVar[type[BaseModel]] = NotesSettings
    AccountInformation: ClassVar[type[BaseModel]] = NotesAccountSettings

    def __init__(self, session: JMAPSession) -> None:  # pyright: ignore[reportMissingSuperCall]
        self.session: JMAPSession = session

    @override
    @asynccontextmanager
    async def lifespan(self) -> AsyncGenerator[None]:
        yield


def session_resource(base: str) -> JSON:
    """Return the session resource of a server whose URLs start with `base`."""
    return {
        "capabilities": {CORE_URN: CORE_SETTINGS, NOTES_URN: {"maxNotes": 100}},
        "accounts": {
            ACCOUNT: {
                "name": EMAIL,
                "isPersonal": True,
                "isReadOnly": False,
                "accountCapabilities": {NOTES_URN: {"canShare": True}},
            }
        },
        "primaryAccounts": {NOTES_URN: ACCOUNT},
        "username": EMAIL,
        "apiUrl": f"{base}/api/",
        "downloadUrl": (
            f"{base}/download/{{accountId}}/{{blobId}}/{{name}}?accept={{type}}"
        ),
        "uploadUrl": f"{base}/upload/{{accountId}}/",
        "eventSourceUrl": (
            f"{base}/events/?types={{types}}&closeafter={{closeafter}}&ping={{ping}}"
        ),
        "state": "s1",
    }


def state_change(state: str, data_type: str = "Note", account: str = ACCOUNT) -> str:
    """Return the push message for `data_type` reaching `state`."""
    return json.dumps(
        {"@type": "StateChange", "changed": {account: {data_type: state}}}
    )


def _from_base64url(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def base64url(data: bytes | str) -> str:
    """Encode `data` (UTF-8, if text) in base64url without padding, as JWTs have it."""
    octets = data.encode() if isinstance(data, str) else data
    return base64.urlsafe_b64encode(octets).rstrip(b"=").decode()


def vapid_public_key(key: ec.EllipticCurvePrivateKey) -> str:
    """Return the public key of `key` as RFC 9749 gives it: uncompressed, base64url."""
    return base64url(
        key.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
    )


def vapid_authorization(
    key: ec.EllipticCurvePrivateKey,
    url: str,
    *,
    claims: JSON | None = None,
    header: JSON | None = None,
) -> str:
    """
    Return the Authorization of a push to `url`, signed by `key` (RFC 8292).

    Its JWT is for the origin of `url`, and expires in 12 hours; `claims` and
    `header` change its claims and header. It is written apart from jmapy's check,
    from cryptography's ECDSA, so that the two check each other.
    """
    parts = urlsplit(url)
    signed = ".".join(
        base64url(json.dumps(part))
        for part in [
            {"typ": "JWT", "alg": "ES256", **(header or {})},
            {
                "aud": f"{parts.scheme}://{parts.netloc}",
                "exp": int(time.time()) + 12 * 60 * 60,
                "sub": "mailto:push@example.com",
                **(claims or {}),
            },
        ]
    )
    r, s = decode_dss_signature(key.sign(signed.encode(), ec.ECDSA(hashes.SHA256())))
    signature = base64url(r.to_bytes(32) + s.to_bytes(32))
    return f"vapid t={signed}.{signature}, k={vapid_public_key(key)}"


def _hkdf(salt: bytes, ikm: bytes, info: bytes, length: int) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=length, salt=salt, info=info).derive(
        ikm
    )


def encrypt_push(
    p256dh: str,
    auth: str,
    plaintext: bytes,
    *,
    record_size: int = 4096,
    padded: list[bytes] | None = None,
) -> bytes:
    """
    Encrypt `plaintext` to a subscription's keys, as a JMAP server does (RFC 8291).

    It goes in records of `record_size`, each with its delimiter. `padded` gives the
    plaintext of the records instead, with their delimiter and padding, for pushes a
    server would never make. It is written apart from jmapy's, from cryptography's
    HKDF, so that the two check each other.
    """
    sender = ec.generate_private_key(ec.SECP256R1())
    sender_public = sender.public_key().public_bytes(
        Encoding.X962, PublicFormat.UncompressedPoint
    )
    receiver_public = _from_base64url(p256dh)
    secret = sender.exchange(
        ec.ECDH(),
        ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), receiver_public),
    )
    key_info = b"WebPush: info\x00" + receiver_public + sender_public
    ikm = _hkdf(_from_base64url(auth), secret, key_info, 32)
    salt = os.urandom(16)
    cipher = AESGCM(_hkdf(salt, ikm, b"Content-Encoding: aes128gcm\x00", 16))
    nonce = int.from_bytes(_hkdf(salt, ikm, b"Content-Encoding: nonce\x00", 12))
    if padded is None:
        size = record_size - 17  # each record has a delimiter and a 16-octet tag
        pieces = [
            plaintext[start : start + size] for start in range(0, len(plaintext), size)
        ] or [b""]
        padded = [
            piece + (b"\x02" if number == len(pieces) - 1 else b"\x01")
            for number, piece in enumerate(pieces)
        ]
    records = b"".join(
        cipher.encrypt((nonce ^ number).to_bytes(12), record, None)
        for number, record in enumerate(padded)
    )
    header = salt + record_size.to_bytes(4) + bytes([len(sender_public)])
    return header + sender_public + records


def _note_id(created_ids: dict[str, str], note_id: str) -> str:
    """Return the id of the note `note_id`: by its creation id, if it starts with #."""
    return created_ids.get(note_id[1:], note_id) if note_id[0] == "#" else note_id


def _method_urn(name: str) -> str:
    """Return the capability a request must use to call the method `name`."""
    if name in {"Blob/upload", "Blob/get", "Blob/lookup"}:
        return BLOB_URN
    if name.startswith(("Principal/", "ShareNotification/")):
        return PRINCIPALS_URN
    return NOTES_URN if name.startswith("Note/") else CORE_URN


@dataclass(eq=False)
class _Stream:
    """An open event stream: the types it pushes (all if None), and what to send."""

    types: set[str] | None
    close_after_state: bool
    queue: asyncio.Queue[str | None] = field(default_factory=asyncio.Queue)
    muted: bool = False
    """Whether it sends nothing, pings included, as a dead connection doesn't."""


@dataclass
class _Socket:
    """An open WebSocket: what to send over it, and the changes it pushes."""

    response: web.WebSocketResponse
    outbox: asyncio.Queue[str | bytes | None] = field(default_factory=asyncio.Queue)
    """What to send, in order; None to close the connection."""
    push_types: set[str] | None = None
    """The types it pushes the changes of, all if None, while pushing."""
    pushing: bool = False
    answering: set[asyncio.Task[None]] = field(default_factory=set[asyncio.Task[None]])

    def send(self, message: JSON) -> None:
        self.outbox.put_nowait(json.dumps(message))


class FakeJMAPServer:
    """
    An in-memory JMAP server with one account of notes.

    It serves the session resource, the API (Core/echo, Blob/copy, and Note/get,
    /changes, /query and /set with result references and creation ids), blob
    uploads and downloads, and an event source that pushes a StateChange to
    subscribers of Note whenever the notes change, pinging as asked. Every endpoint
    wants EMAIL and PASSWORD as basic auth, or TOKEN or one of `tokens` as a bearer
    token. Each request must use the capabilities
    of its methods, and only those the server names, as RFC 8620 has it.

    With `blob` set, it supports the blob extension too (Blob/upload, /get and
    /lookup, which finds the notes whose "blobId" is the blob).

    It keeps push subscriptions too (PushSubscription/get and /set), POSTing a
    PushVerification to each one made, and a StateChange to the verified ones of
    Note whenever the notes change, encrypted to those with keys. With a
    `vapid_key`, it signs each push with the key the subscription was made under
    (RFC 9749).

    With `websocket` set, it has a WebSocket too (RFC 8887), which takes requests,
    answering each as soon as it is done, and pushes changes when asked, giving the
    notes' state as its pushState.

    With `principals` set, it supports the sharing extension too (RFC 9670):
    Principal/get, /query and /set, and ShareNotification/get, /query and /set. A
    query gives every object, whatever its filter and sort, which a test reads in
    api_requests.
    """

    def __init__(self) -> None:  # noqa: PLR0915  # an attribute for each knob
        self.notes: dict[str, JSON] = {}
        self.state: int = 0
        self.log: list[tuple[int, str, str]] = []
        """Every change to the notes: the state it led to, its kind and the note."""
        self.blobs: dict[str, bytes] = {}
        self.blob: JSON | None = None
        """
        The account's settings of the blob extension (RFC 9404), such as
        BLOB_SETTINGS: the server supports it if set.
        """
        self.principals: dict[str, JSON] | None = None
        """
        The account's Principals by id (RFC 9670): the server supports the sharing
        extension if set. The first is the user's own, which owns the account, and
        the only one the user may change: its name, description and time zone.
        """
        self.share_notifications: dict[str, JSON] = {}
        """The user's ShareNotifications by id, which they may only destroy."""
        self.sharing_state: int = 0
        """The state of the Principals and ShareNotifications, which a /set changes."""
        self.accounts: JSON = {}
        """The accounts the session resource lists besides ACCOUNT, by id."""
        self.unplaced_pages: bool = False
        """Whether a Note/query says that every page is at 0, wherever it is."""
        self.stateless: bool = False
        """Whether a Note/get says no state, as a server that keeps none does."""
        self.api_requests: list[JSON] = []
        self.api_headers: list[dict[str, str]] = []
        """The headers of each API request."""
        self.downloads: list[str] = []
        """The path and query of each download, as sent."""
        self.ping_interval: float | None = None
        """
        The seconds the event source pings after, whatever it is asked; as asked
        when None. Real servers keep it to their own least and most.
        """
        self.event_requests: list[dict[str, str]] = []
        """The query of each event source connection."""
        self.connections: list[tuple[str, object]] = []
        """
        The path of every request and the TCP connection it came in on; holding the
        connections keeps them apart, as a closed one's identity can't be reused.
        """
        self.failure: tuple[int, str, str] | None = None
        """
        What the API and uploads answer instead, when set: a status, a content type
        and a body.
        """
        self.tokens: set[str] = set()
        """The bearer tokens that log in besides TOKEN, as a FakeOAuthServer grants."""
        self.relative_urls: bool = False
        """Whether the session resource gives its URLs relative to itself."""
        self.max_objects_in_get: int = CORE_SETTINGS["maxObjectsInGet"]  # pyright: ignore[reportAttributeAccessIssue]
        """The session's maxObjectsInGet: a Note/get of more ids is refused."""
        self.max_concurrent_requests: int = CORE_SETTINGS["maxConcurrentRequests"]  # pyright: ignore[reportAttributeAccessIssue]
        """The session's maxConcurrentRequests."""
        self.limits: dict[str, int] = {}
        """Core settings that the session resource gives instead of CORE_SETTINGS'."""
        self.account_capabilities: JSON = {}
        """Capabilities the account has besides notes, which the session hasn't."""
        self.session_state: str = "s1"
        """The session resource's state, which each API response gives too."""
        self.session_failure: int | None = None
        """The status the session resource answers with instead, when set."""
        self.session_requests: int = 0
        """How many times the session resource was fetched."""
        self.events_path: str = "/events/"
        """
        The path of the event source that the session resource gives; it is served
        at /events/ and at /v2/events/.
        """
        self.event_paths: list[str] = []
        """The path of each event source connection."""
        self.api_delay: float = 0.0
        """Seconds each API request takes to answer."""
        self.most_in_flight: int = 0
        """The most API requests that were being answered at once."""
        self._in_flight: int = 0
        self.truncates_get_all: bool = False
        """
        Whether a Note/get of every note gives only the first maxObjectsInGet, as
        Stalwart does, rather than refusing with requestTooLarge as RFC 8620 has it.
        """
        self.query_limit: int | None = None
        """The most ids a Note/query gives, when set; it says so in its `limit`."""
        self.errors: dict[str, str] = {}
        """The error type each method named here answers with instead."""
        self.oldest_state: int = 0
        """The oldest state Note/changes can go from; older ones are forgotten."""
        self.after_answer: Callable[[], object] | None = None
        """Called once, when the next API request is answered but not yet sent."""
        self.push_refused: bool = False
        """Whether the event source answers 503 instead of streaming events."""
        self.subscriptions: dict[str, JSON] = {}
        """The push subscriptions by ID, with their url and keys."""
        self.codes: dict[str, str] = {}
        """The verification code pushed to each subscription."""
        self.verified: set[str] = set()
        """The subscriptions set to their code, which changes are pushed to."""
        self.push_lifetime: dt.timedelta = dt.timedelta(days=7)
        """
        How long a subscription lasts from when it is made, and the longest an
        update keeps it from then.
        """
        self.push_renewable: bool = True
        """Whether an update can keep a subscription past the expiry it has."""
        self.refuse_renewals: str | None = None
        """The error type each update of a subscription's expiry fails with, if set."""
        self.pushes: list[tuple[str, dict[str, str], int | str]] = []
        """Each push: the URL, its headers, and the status answered or the error."""
        self.vapid_key: ec.EllipticCurvePrivateKey | None = None
        """
        The key it signs pushes with (RFC 9749), which the session resource gives;
        when None, it signs none. rotate_vapid_key changes it as servers do.
        """
        self._signers: dict[str, ec.EllipticCurvePrivateKey] = {}
        """The VAPID key each subscription was made under, which signs its pushes."""
        self.websocket: bool = False
        """Whether the session resource gives the WebSocket capability."""
        self.ws_supports_push: bool = True
        """Whether the WebSocket pushes changes, as its capability says."""
        self.ws_protocol: str | None = "jmap"
        """The subprotocol the WebSocket speaks; with None, it speaks none."""
        self.ws_push_types: set[str] | None = None
        """
        The types the WebSocket can push the changes of, when set. An enable naming
        another is refused with a RequestError that names no request, as Stalwart
        refuses it.
        """
        self.ws_refused: bool = False
        """Whether a WebSocket handshake is answered with 503."""
        self.ws_path: str = "/ws/"
        """The WebSocket's path, which the capability gives: /ws/ or /v2/ws/."""
        self.ws_handshakes: list[tuple[str, dict[str, str]]] = []
        """The path and headers of each WebSocket handshake."""
        self.ws_received: list[JSON | str] = []
        """Each message over a WebSocket, read as JSON if it is."""
        self.ws_requests: list[JSON] = []
        """Each Request over a WebSocket."""
        self.ws_reply: Callable[[str], JSON] | None = None
        """
        Given the id of each Request over a WebSocket, when set; what it returns is
        sent instead of the answer.
        """
        self._pushing: set[asyncio.Task[None]] = set()
        self._streams: list[_Stream] = []
        self._sockets: list[_Socket] = []
        self._next_id: int = 0

    def app(self) -> web.Application:
        @web.middleware
        async def require_login(
            request: web.Request, handler: Handler
        ) -> web.StreamResponse:
            self.connections.append((request.path, request.transport))
            accepted = {
                encode_basic_auth(EMAIL, PASSWORD),
                *(f"Bearer {token}" for token in (TOKEN, *self.tokens)),
            }
            if request.headers.get("Authorization") not in accepted:
                raise web.HTTPUnauthorized
            return await handler(request)

        app = web.Application(middlewares=[require_login])
        _ = app.router.add_get("/.well-known/jmap", self._session)
        _ = app.router.add_post("/api/", self._api)
        _ = app.router.add_post("/upload/{account}/", self._upload)
        _ = app.router.add_get("/download/{account}/{blob}/{name}", self._download)
        _ = app.router.add_get("/events/", self._events)
        _ = app.router.add_get("/v2/events/", self._events)
        _ = app.router.add_get("/ws/", self._websocket)
        _ = app.router.add_get("/v2/ws/", self._websocket)
        return app

    def add_note(self, title: str) -> str:
        """Create a note as another client would, and return its ID."""
        return self.set({"create": {"k": {"title": title}}})[1]["created"]["k"]["id"]  # pyright: ignore[reportAny]

    def rotate_vapid_key(self, *, keep_old: bool = False) -> None:
        """
        Sign pushes with a new VAPID key from now on, as RFC 9749 has it (section 5).

        The session resource changes, and with it its state. The subscriptions made
        under the old key are destroyed, once pushed a last StateChange, signed with
        the old key, which has a client ask and so learn of the new one; with
        `keep_old`, they go on being pushed to, as in a transition, instead.
        """
        old = self.vapid_key
        self.vapid_key = ec.generate_private_key(ec.SECP256R1())
        self._next_id += 1
        self.session_state = f"{self.session_state}-{self._next_id}"
        if keep_old:
            return
        for subscription_id in [i for i, k in self._signers.items() if k is old]:
            if subscription_id in self.verified:
                self._push(
                    subscription_id,
                    cast("JSON", json.loads(state_change(str(self.state)))),
                )
            del self.subscriptions[subscription_id], self._signers[subscription_id]
            self.verified.discard(subscription_id)

    def hang_up(self) -> None:
        """End every open event stream."""
        for stream in self._streams:
            stream.queue.put_nowait(None)

    @property
    def streaming(self) -> int:
        """How many event streams are open."""
        return len(self._streams)

    def ws_send(self, message: str | bytes) -> None:
        """Send `message` over every open WebSocket, as it is."""
        for socket in self._sockets:
            socket.outbox.put_nowait(message)

    def ws_drop(self) -> None:
        """Close every open WebSocket."""
        for socket in self._sockets:
            socket.outbox.put_nowait(None)

    def hush(self) -> None:
        """Have every open event stream send nothing more, but stay open."""
        for stream in self._streams:
            stream.muted = True

    async def settle(self) -> None:
        """Wait for the pushes under way to be answered."""
        _ = await asyncio.gather(*self._pushing, return_exceptions=True)

    async def _session(self, request: web.Request) -> web.Response:
        self.session_requests += 1
        if self.session_failure is not None:
            return web.Response(status=self.session_failure)
        base = "" if self.relative_urls else str(request.url.origin())
        resource = session_resource(base)
        resource["capabilities"][CORE_URN] = {
            **CORE_SETTINGS,
            "maxObjectsInGet": self.max_objects_in_get,
            "maxConcurrentRequests": self.max_concurrent_requests,
            **self.limits,
        }
        cast("JSON", resource["accounts"][ACCOUNT]["accountCapabilities"]).update(
            self.account_capabilities
        )
        if self.blob is not None:
            resource["capabilities"][BLOB_URN] = {}
            resource["accounts"][ACCOUNT]["accountCapabilities"][BLOB_URN] = self.blob
            resource["primaryAccounts"][BLOB_URN] = ACCOUNT
        if self.principals is not None:
            mine = next(iter(self.principals), None)
            resource["capabilities"][PRINCIPALS_URN] = {}
            of_account = cast(
                "JSON", resource["accounts"][ACCOUNT]["accountCapabilities"]
            )
            of_account[PRINCIPALS_URN] = {"currentUserPrincipalId": mine}
            if mine is not None:
                of_account[PRINCIPALS_OWNER_URN] = {
                    "accountIdForPrincipal": ACCOUNT,
                    "principalId": mine,
                }
            resource["primaryAccounts"][PRINCIPALS_URN] = ACCOUNT
        cast("JSON", resource["accounts"]).update(self.accounts)
        if self.vapid_key is not None:
            resource["capabilities"][VAPID_URN] = {
                "applicationServerKey": vapid_public_key(self.vapid_key)
            }
        if self.websocket:
            resource["capabilities"][WEBSOCKET_URN] = {
                # Relative to the session resource, if the others are.
                "url": f"{base.replace('http', 'ws', 1)}{self.ws_path}",
                "supportsPush": self.ws_supports_push,
            }
        resource["state"] = self.session_state
        resource["eventSourceUrl"] = cast("str", resource["eventSourceUrl"]).replace(
            "/events/", self.events_path
        )
        return web.json_response(resource)

    def _failed(self) -> web.Response | None:
        if self.failure is None:
            return None
        status, content_type, body = self.failure
        return web.Response(status=status, content_type=content_type, text=body)

    async def _api(self, request: web.Request) -> web.Response:
        if (failed := self._failed()) is not None:
            return failed
        body = cast("JSON", await request.json())
        self.api_requests.append(body)
        self.api_headers.append(dict(request.headers))
        answer = await self.answer(body)
        if "methodResponses" not in answer:
            return web.json_response(
                answer,
                status=cast("int", answer["status"]),
                content_type="application/problem+json",
            )
        return web.json_response(answer)

    async def answer(self, body: JSON) -> JSON:
        """
        Answer the API request `body`: with a response, or a problem.

        It takes api_delay to; a Core/echo with a `sleep` argument takes that many
        seconds more.
        """
        self._in_flight += 1
        self.most_in_flight = max(self.most_in_flight, self._in_flight)
        sleep = max(
            (
                cast("float", args.get("sleep", 0))
                for name, args, _ in cast(
                    "list[tuple[str, JSON, str]]", body["methodCalls"]
                )
                if name == "Core/echo"
            ),
            default=0,
        )
        try:
            await asyncio.sleep(self.api_delay + sleep)
        finally:
            self._in_flight -= 1
        using = set(cast("list[str]", body["using"]))
        # Those it names only in its account too, as Stalwart its own.
        supported = {CORE_URN, NOTES_URN, *self.account_capabilities}
        if self.blob:
            supported.add(BLOB_URN)
        if self.principals is not None:
            supported.add(PRINCIPALS_URN)
        if unknown := using - supported:
            # The whole request is refused (RFC 8620, section 3.6.1).
            return {
                "type": UNKNOWN_CAPABILITY,
                "status": 400,
                "detail": f"Unknown capabilities: {', '.join(sorted(unknown))}",
            }
        responses: list[list[object]] = []
        created_ids = dict(cast("dict[str, str]", body.get("createdIds") or {}))
        for name, args, call_id in cast(
            "list[tuple[str, JSON, str]]", body["methodCalls"]
        ):
            resolved = self._resolve(args, responses)
            if resolved is None:
                responses.append(["error", {"type": "invalidResultReference"}, call_id])
            elif name in self.errors:
                responses.append(["error", {"type": self.errors[name]}, call_id])
            elif _method_urn(name) not in using:
                # As if the server hadn't the method (RFC 8620, section 3.6.2).
                responses.append(["error", {"type": "unknownMethod"}, call_id])
            else:
                result = self._call(name, resolved, created_ids, using)
                responses.append([*result, call_id])
        if (after_answer := self.after_answer) is not None:
            self.after_answer = None
            _ = after_answer()
        answer: JSON = {
            "methodResponses": responses,
            "sessionState": self.session_state,
        }
        # Only to a request that sent them (RFC 8620, section 3.3).
        if "createdIds" in body:
            answer["createdIds"] = created_ids
        return answer

    @staticmethod
    def _resolve(args: JSON, responses: list[list[object]]) -> JSON | None:
        """
        Replace result references ("#ids": {"resultOf": ...}) with their values.

        None if one refers to no result of its name, such as a call that failed.
        """
        resolved: JSON = {}
        for key, value in args.items():  # pyright: ignore[reportAny]
            if not key.startswith("#"):
                resolved[key] = value
                continue
            reference = cast("dict[str, str]", value)
            result = next(
                (
                    cast("JSON", args)
                    for name, args, call_id in responses
                    if call_id == reference["resultOf"] and name == reference["name"]
                ),
                None,
            )
            if result is None:
                return None
            resolved[key[1:]] = result[reference["path"].strip("/")]
        return resolved

    def _call(
        self, name: str, args: JSON, created_ids: dict[str, str], using: set[str]
    ) -> tuple[str, JSON]:
        principals = self.principals or {}
        methods: dict[str, Callable[[JSON], tuple[str, JSON]]] = {
            "Core/echo": lambda args: (name, args),
            "Blob/copy": lambda args: (name, self._copy_blobs(args)),
            "Blob/upload": lambda args: (name, self._upload_blobs(args, created_ids)),
            "Blob/get": lambda args: (name, self._get_blobs(args, created_ids)),
            "Blob/lookup": lambda args: self._lookup_blobs(args, created_ids, using),
            "Note/get": self._get,
            "Note/changes": self._changes,
            "Note/query": lambda args: (name, self._query(args)),
            "Note/set": lambda args: self.set(args, created_ids),
            "PushSubscription/get": self._get_subscriptions,
            "PushSubscription/set": lambda args: (name, self._set_subscriptions(args)),
            "Principal/get": lambda args: (name, self._get_shared(principals, args)),
            "Principal/query": lambda args: (
                name,
                self._query_shared(principals, args),
            ),
            "Principal/set": lambda args: (name, self._set_principals(args)),
            "ShareNotification/get": lambda args: (
                name,
                self._get_shared(self.share_notifications, args),
            ),
            "ShareNotification/query": lambda args: (
                name,
                self._query_shared(self.share_notifications, args),
            ),
            "ShareNotification/set": lambda args: (
                name,
                self._set_notifications(args),
            ),
        }
        method = methods.get(name)
        return ("error", {"type": "unknownMethod"}) if method is None else method(args)

    def _get_shared(self, objects: dict[str, JSON], args: JSON) -> JSON:
        """Answer a /get of `objects`: the Principals, or the ShareNotifications."""
        ids = cast("list[str] | None", args.get("ids"))
        ids = list(objects) if ids is None else ids
        return {
            "accountId": ACCOUNT,
            "state": str(self.sharing_state),
            "list": [objects[i] for i in ids if i in objects],
            "notFound": [i for i in ids if i not in objects],
        }

    def _query_shared(self, objects: dict[str, JSON], args: JSON) -> JSON:
        """Answer a /query of `objects` with every one, in the order they were made."""
        position = cast("int", args.get("position", 0))
        limit = cast("int | None", args.get("limit"))
        ids = list(objects)[position:]
        return {
            "accountId": ACCOUNT,
            "queryState": str(self.sharing_state),
            "canCalculateChanges": False,
            "position": position,
            "ids": ids if limit is None else ids[:limit],
        }

    def _set_principals(self, args: JSON) -> JSON:
        """Answer a Principal/set: the user may change their own, and nothing else."""
        principals = self.principals or {}
        mine = next(iter(principals), None)
        forbidden = {"type": "forbidden"}
        old = self.sharing_state
        updated: JSON = {}
        not_updated: JSON = {}
        for principal, patch in cast(
            "dict[str, JSON]", args.get("update") or {}
        ).items():
            if principal == mine and set(patch) <= {"name", "description", "timeZone"}:
                principals[principal].update(patch)
                updated[principal] = None
                self.sharing_state += 1
            else:
                not_updated[principal] = forbidden
        return {
            "accountId": ACCOUNT,
            "oldState": str(old),
            "newState": str(self.sharing_state),
            "updated": updated,
            "notUpdated": not_updated,
            "notCreated": dict.fromkeys(args.get("create") or {}, forbidden),
            "notDestroyed": dict.fromkeys(args.get("destroy") or [], forbidden),
        }

    def _set_notifications(self, args: JSON) -> JSON:
        """Answer a ShareNotification/set, which may only destroy (RFC 9670, 3.3)."""
        forbidden = {"type": "forbidden"}
        old = self.sharing_state
        asked = cast("list[str]", args.get("destroy") or [])
        destroyed = [i for i in asked if self.share_notifications.pop(i, None)]
        self.sharing_state += len(destroyed)
        return {
            "accountId": ACCOUNT,
            "oldState": str(old),
            "newState": str(self.sharing_state),
            "destroyed": destroyed,
            "notDestroyed": {
                i: {"type": "notFound"} for i in asked if i not in destroyed
            },
            "notCreated": dict.fromkeys(args.get("create") or {}, forbidden),
            "notUpdated": dict.fromkeys(args.get("update") or {}, forbidden),
        }

    def _get(self, args: JSON) -> tuple[str, JSON]:
        ids = cast("list[str] | None", args.get("ids"))
        too_many = len(self.notes if ids is None else ids) > self.max_objects_in_get
        if ids is None and too_many and self.truncates_get_all:
            ids = list(self.notes)[: self.max_objects_in_get]
        elif too_many:
            return "error", {"type": "requestTooLarge"}
        elif ids is None:
            ids = list(self.notes)
        properties = cast("list[str] | None", args.get("properties"))
        return "Note/get", {
            "accountId": ACCOUNT,
            **({} if self.stateless else {"state": str(self.state)}),
            "list": [
                {
                    k: v
                    for k, v in self.notes[i].items()  # pyright: ignore[reportAny]
                    if properties is None or k in {"id", *properties}
                }
                for i in ids
                if i in self.notes
            ],
            "notFound": [i for i in ids if i not in self.notes],
        }

    def _query(self, args: JSON) -> JSON:
        """Answer a Note/query, in the order the notes were made."""
        position = cast("int", args.get("position", 0))
        limit = cast("int | None", args.get("limit"))
        capped = self.query_limit is not None and (
            limit is None or limit > self.query_limit
        )
        if capped:
            limit = self.query_limit
        ids = list(self.notes)[position:]
        result: JSON = {
            "accountId": ACCOUNT,
            "queryState": str(self.state),
            "canCalculateChanges": False,
            "position": 0 if self.unplaced_pages else position,
            "ids": ids if limit is None else ids[:limit],
        }
        if args.get("calculateTotal"):
            result["total"] = len(self.notes)
        if capped:
            result["limit"] = limit
        return result

    def _changes_until(self, since: int, limit: int | None) -> int:
        """Give the state the changes since `since` go to, in at most `limit`."""
        # Whole states at a time, as many as fit, but at least one.
        until = since
        for state in sorted({state for state, _, _ in self.log if state > since}):
            count = sum(since < s <= state for s, _, _ in self.log)
            if limit is not None and until > since and count > limit:
                break
            until = state
        return until

    def _changes(self, args: JSON) -> tuple[str, JSON]:
        since = int(cast("str", args["sinceState"]))
        if since > self.state or since < self.oldest_state:
            return "error", {"type": "cannotCalculateChanges"}

        until = self._changes_until(since, cast("int | None", args.get("maxChanges")))
        created: list[str] = []
        updated: list[str] = []
        destroyed: list[str] = []
        for state, kind, note_id in self.log:
            if not since < state <= until:
                continue
            if kind == "created":
                created.append(note_id)
            elif kind == "updated" and note_id not in created + updated:
                updated.append(note_id)
            elif kind == "destroyed":
                if note_id in created:
                    created.remove(note_id)
                    continue
                if note_id in updated:
                    updated.remove(note_id)
                destroyed.append(note_id)
        return "Note/changes", {
            "accountId": ACCOUNT,
            "oldState": str(since),
            "newState": str(until),
            "hasMoreChanges": until < self.state,
            "created": created,
            "updated": updated,
            "destroyed": destroyed,
        }

    def _copy_blobs(self, args: JSON) -> JSON:
        """Answer a Blob/copy, as if each blob were copied to the other account."""
        blob_ids = cast("list[str]", args["blobIds"])
        return {
            "fromAccountId": args["fromAccountId"],
            "accountId": args["accountId"],
            "copied": {b: f"{b}-copy" for b in blob_ids if b in self.blobs} or None,
            "notCopied": {
                b: {"type": "blobNotFound"} for b in blob_ids if b not in self.blobs
            }
            or None,
        }

    def _new_blob(self, data: bytes) -> str:
        """Keep the blob of `data`, and return its id."""
        blob_id = f"b{len(self.blobs) + 1}"
        self.blobs[blob_id] = data
        return blob_id

    def _joined(self, sources: list[JSON], created_ids: dict[str, str]) -> bytes | None:
        """Join the data sources of a Blob/upload; None if one is invalid (RFC 9404)."""
        parts: list[bytes] = []
        for source in sources:
            if "data:asText" in source:
                parts.append(cast("str", source["data:asText"]).encode())
                continue
            if "data:asBase64" in source:
                try:
                    parts.append(
                        base64.b64decode(
                            cast("str", source["data:asBase64"]), validate=True
                        )
                    )
                except binascii.Error:
                    return None
                continue
            blob = self.blobs.get(_note_id(created_ids, cast("str", source["blobId"])))
            offset = cast("int", source.get("offset", 0))
            length = cast("int | None", source.get("length"))
            end = None if length is None else offset + length
            # A range past the end is invalid, unlike Blob/get's.
            if blob is None or offset > len(blob) or (end or 0) > len(blob):
                return None
            parts.append(blob[offset:end])
        return b"".join(parts)

    def _upload_blobs(self, args: JSON, created_ids: dict[str, str]) -> JSON:
        """Answer a Blob/upload, which "#" names the blobs made earlier by."""
        created: dict[str, JSON] = {}
        not_created: dict[str, JSON] = {}
        for creation_id, upload in cast("dict[str, JSON]", args["create"]).items():
            data = self._joined(cast("list[JSON]", upload["data"]), created_ids)
            if data is None:
                not_created[creation_id] = {"type": "invalidProperties"}
                continue
            blob_id = self._new_blob(data)
            created_ids[creation_id] = blob_id
            created[creation_id] = {
                "id": blob_id,
                "type": upload.get("type"),
                "size": len(data),
            }
        return {
            "accountId": args["accountId"],
            "created": created or None,
            "notCreated": not_created or None,
        }

    def _get_blobs(self, args: JSON, created_ids: dict[str, str]) -> JSON:
        """Answer a Blob/get, giving data and size unless asked otherwise."""
        ids = [_note_id(created_ids, i) for i in cast("list[str]", args["ids"])]
        properties = cast("list[str]", args.get("properties") or ["data", "size"])
        offset = cast("int", args.get("offset") or 0)
        length = cast("int | None", args.get("length"))
        found: list[JSON] = []
        for blob_id in ids:
            if blob_id not in self.blobs:
                continue
            blob = self.blobs[blob_id]
            end = len(blob) if length is None else offset + length
            part = blob[offset:end]
            entry: JSON = {"id": blob_id}
            if end > len(blob):
                entry["isTruncated"] = True
            for prop in properties:
                if prop == "size":
                    entry["size"] = len(blob)
                elif prop.startswith("digest:"):
                    digest = hashlib.new(DIGESTS[prop[7:]], part).digest()
                    entry[prop] = base64.b64encode(digest).decode()
                elif prop == "data:asBase64":
                    entry[prop] = base64.b64encode(part).decode()
                else:
                    self._blob_text(entry, part, as_text=prop == "data:asText")
            found.append(entry)
        return {
            "accountId": args["accountId"],
            "list": found,
            "notFound": [i for i in ids if i not in self.blobs],
        }

    @staticmethod
    def _blob_text(entry: JSON, part: bytes, *, as_text: bool) -> None:
        """
        Give `part` as data:asText, or if asked only for "data", base64 if not UTF-8.

        data:asText is null for bytes that aren't UTF-8 (RFC 9404, section 4.2).
        """
        try:
            entry["data:asText"] = part.decode()
        except UnicodeDecodeError:
            if as_text:
                entry["data:asText"] = None
                entry["isEncodingProblem"] = True
            else:
                entry["data:asBase64"] = base64.b64encode(part).decode()

    def _lookup_blobs(
        self, args: JSON, created_ids: dict[str, str], using: set[str]
    ) -> tuple[str, JSON]:
        """
        Answer a Blob/lookup, finding the notes whose "blobId" is each blob.

        Only Note can be looked in, and only by a request using its capability.
        """
        type_names = cast("list[str]", args["typeNames"])
        if set(type_names) - {"Note"} or NOTES_URN not in using:
            return "error", {"type": "unknownDataType"}
        ids = [_note_id(created_ids, i) for i in cast("list[str]", args["ids"])]
        return "Blob/lookup", {
            "accountId": args["accountId"],
            "list": [
                {
                    "id": blob_id,
                    "matchedIds": {
                        "Note": [
                            note_id
                            for note_id, note in self.notes.items()
                            if note.get("blobId") == blob_id
                        ]
                    },
                }
                for blob_id in ids
                if blob_id in self.blobs
            ],
            "notFound": [i for i in ids if i not in self.blobs],
        }

    def set(
        self, args: JSON, created_ids: dict[str, str] | None = None
    ) -> tuple[str, JSON]:
        """
        Apply a Note/set call.

        A "#" id is the note made by that creation id: in `created_ids`, which takes
        the notes this call makes too.
        """
        created_ids = {} if created_ids is None else created_ids
        note_id_of = partial(_note_id, created_ids)
        expected = cast("str | None", args.get("ifInState"))
        if expected is not None and expected != str(self.state):
            return "error", {"type": "stateMismatch"}

        old_state = str(self.state)
        changes: list[tuple[str, str]] = []
        created: dict[str, JSON] = {}
        updated: dict[str, None] = {}
        destroyed: list[str] = []
        not_found: dict[str, dict[str, JSON]] = {"update": {}, "destroy": {}}

        for creation_id, note in cast(
            "dict[str, JSON]", args.get("create") or {}
        ).items():
            self._next_id += 1
            note_id = f"n{self._next_id}"
            self.notes[note_id] = {**note, "id": note_id}
            created[creation_id] = {"id": note_id}
            created_ids[creation_id] = note_id
            changes.append(("created", note_id))
        for asked, patch in cast("dict[str, JSON]", args.get("update") or {}).items():
            note_id = note_id_of(asked)
            if note_id not in self.notes:
                not_found["update"][note_id] = {"type": "notFound"}
                continue
            self.notes[note_id].update(patch)
            updated[note_id] = None
            changes.append(("updated", note_id))
        for note_id in map(note_id_of, cast("list[str]", args.get("destroy") or [])):
            if self.notes.pop(note_id, None) is None:
                not_found["destroy"][note_id] = {"type": "notFound"}
                continue
            destroyed.append(note_id)
            changes.append(("destroyed", note_id))

        if changes:
            self.state += 1
            self.log.extend((self.state, kind, note_id) for kind, note_id in changes)
            self._push_change()

        return "Note/set", {
            "accountId": ACCOUNT,
            "oldState": old_state,
            "newState": str(self.state),
            "created": created,
            "updated": updated,
            "destroyed": destroyed,
            "notCreated": {},
            "notUpdated": not_found["update"],
            "notDestroyed": not_found["destroy"],
        }

    def _push_change(self) -> None:
        """
        Push the notes' new state to those listening for Note's.

        That is over the event streams and WebSockets that push it, and to the
        verified subscriptions of Note.
        """
        for stream in self._streams:
            if stream.types is None or "Note" in stream.types:
                stream.queue.put_nowait(state_change(str(self.state)))
        for socket in self._sockets:
            self._ws_push(socket)
        now = dt.datetime.now(dt.UTC)
        for subscription_id, subscription in self.subscriptions.items():
            pushed = cast("list[str] | None", subscription["types"])
            expires = dt.datetime.fromisoformat(cast("str", subscription["expires"]))
            if (
                subscription_id in self.verified
                and (pushed is None or "Note" in pushed)
                and expires > now
            ):
                self._push(
                    subscription_id,
                    cast("JSON", json.loads(state_change(str(self.state)))),
                )

    def _get_subscriptions(self, args: JSON) -> tuple[str, JSON]:
        """Answer a PushSubscription/get, never with a url or keys (RFC 8620, 7.2.1)."""
        properties = cast("list[str] | None", args.get("properties"))
        if properties is not None and {"url", "keys"} & set(properties):
            return "error", {"type": "forbidden"}
        ids = cast("list[str] | None", args.get("ids"))
        ids = list(self.subscriptions) if ids is None else ids
        return "PushSubscription/get", {
            "list": [
                {
                    k: v
                    for k, v in self.subscriptions[i].items()  # pyright: ignore[reportAny]
                    if k not in {"url", "keys"}
                    and (properties is None or k in {"id", *properties})
                }
                for i in ids
                if i in self.subscriptions
            ],
            "notFound": [i for i in ids if i not in self.subscriptions],
        }

    def _set_subscriptions(self, args: JSON) -> JSON:
        """Answer a PushSubscription/set, with null for each kind it has none of."""
        created: dict[str, JSON] = {}
        updated: dict[str, JSON | None] = {}
        destroyed: list[str] = []
        refused: dict[str, dict[str, JSON]] = {
            "create": {},
            "update": {},
            "destroy": {},
        }

        now = dt.datetime.now(dt.UTC)
        for creation_id, subscription in cast(
            "dict[str, JSON]", args.get("create") or {}
        ).items():
            if subscription.get("verificationCode") is not None:
                refused["create"][creation_id] = {"type": "invalidProperties"}
                continue
            expiry = utc_date(now + self.push_lifetime)
            self._next_id += 1
            subscription_id = f"p{self._next_id}"
            self.subscriptions[subscription_id] = {
                "keys": None,
                "types": None,
                **subscription,
                "id": subscription_id,
                "verificationCode": None,
                "expires": expiry,
            }
            self.codes[subscription_id] = f"code-{subscription_id}"
            if self.vapid_key is not None:
                self._signers[subscription_id] = self.vapid_key
            created[creation_id] = {"id": subscription_id, "expires": expiry}
            self._push(
                subscription_id,
                {
                    "@type": "PushVerification",
                    "pushSubscriptionId": subscription_id,
                    "verificationCode": self.codes[subscription_id],
                },
            )
        for subscription_id, patch in cast(
            "dict[str, JSON]", args.get("update") or {}
        ).items():
            if (refusal := self._refusal(subscription_id, patch)) is not None:
                refused["update"][subscription_id] = {"type": refusal}
                continue
            changes = dict(patch)
            # Only what it set otherwise than asked goes back (RFC 8620, 5.3).
            server_set: JSON | None = None
            if "expires" in changes:
                changes["expires"], server_set = self._expiry(
                    subscription_id, cast("str | None", changes["expires"]), now
                )
            self.subscriptions[subscription_id].update(changes)
            if "verificationCode" in changes:
                self.verified.add(subscription_id)
            updated[subscription_id] = server_set
        for subscription_id in cast("list[str]", args.get("destroy") or []):
            if self.subscriptions.pop(subscription_id, None) is None:
                refused["destroy"][subscription_id] = {"type": "notFound"}
                continue
            self.verified.discard(subscription_id)
            _ = self._signers.pop(subscription_id, None)
            destroyed.append(subscription_id)

        return {
            "created": created or None,
            "updated": updated or None,
            "destroyed": destroyed or None,
            "notCreated": refused["create"] or None,
            "notUpdated": refused["update"] or None,
            "notDestroyed": refused["destroy"] or None,
        }

    def _refusal(self, subscription_id: str, patch: JSON) -> str | None:
        """Give the type of error an update of `patch` fails with, if it does."""
        if subscription_id not in self.subscriptions:
            return "notFound"
        code = self.codes[subscription_id]
        if {"url", "keys"} & set(patch) or patch.get("verificationCode", code) != code:
            return "invalidProperties"
        return self.refuse_renewals if "expires" in patch else None

    def _expiry(
        self, subscription_id: str, asked: str | None, now: dt.datetime
    ) -> tuple[str, JSON | None]:
        """
        Give the expiry that an update asking for `asked` sets.

        That is no later than push_lifetime from now. Give it again too, unless it
        is what was asked.
        """
        latest = now + self.push_lifetime
        if not self.push_renewable:
            current = cast("str", self.subscriptions[subscription_id]["expires"])
            latest = min(latest, dt.datetime.fromisoformat(current))
        wanted = None if asked is None else dt.datetime.fromisoformat(asked)
        expiry = latest if wanted is None else min(wanted, latest)
        return utc_date(expiry), None if expiry == wanted else {
            "expires": utc_date(expiry)
        }

    def _push(self, subscription_id: str, message: JSON) -> None:
        """POST `message` to a subscription's URL, encrypted if it has keys."""
        subscription = self.subscriptions[subscription_id]
        url = cast("str", subscription["url"])
        body = json.dumps(message).encode()
        headers = {"Content-Type": "application/json", "TTL": "60"}
        if (signer := self._signers.get(subscription_id)) is not None:
            headers["Authorization"] = vapid_authorization(signer, url)
        if (keys := cast("dict[str, str] | None", subscription["keys"])) is not None:
            body = encrypt_push(keys["p256dh"], keys["auth"], body)
            headers["Content-Encoding"] = "aes128gcm"
        task = asyncio.get_running_loop().create_task(self._post(url, headers, body))
        self._pushing.add(task)
        task.add_done_callback(self._pushing.discard)

    async def _post(self, url: str, headers: dict[str, str], body: bytes) -> None:
        try:
            async with (
                ClientSession() as client,
                client.post(url, headers=headers, data=body) as response,
            ):
                self.pushes.append((url, headers, response.status))
        except ClientError as error:
            self.pushes.append((url, headers, repr(error)))

    async def _upload(self, request: web.Request) -> web.Response:
        if (failed := self._failed()) is not None:
            return failed
        data = await request.read()
        return web.json_response(
            {
                "accountId": request.match_info["account"],
                "blobId": self._new_blob(data),
                "type": request.content_type,
                "size": len(data),
            }
        )

    async def _download(self, request: web.Request) -> web.Response:
        self.downloads.append(request.raw_path)
        blob = self.blobs.get(request.match_info["blob"])
        if blob is None:
            raise web.HTTPNotFound(text="<html>not found</html>")
        return web.Response(body=blob)

    async def _events(self, request: web.Request) -> web.StreamResponse:
        self.event_requests.append(dict(request.query))
        self.event_paths.append(request.path)
        if self.push_refused:
            return web.Response(status=503)
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        _ = await response.prepare(request)
        types = request.query["types"]
        stream = _Stream(
            None if types == "*" else set(types.split(",")),
            close_after_state=request.query["closeafter"] == "state",
        )
        asked = float(request.query["ping"])
        interval = asked if self.ping_interval is None else self.ping_interval
        self._streams.append(stream)
        try:
            await self._stream(response, stream, interval)
        except ConnectionResetError:
            pass
        finally:
            self._streams.remove(stream)
        return response

    async def _websocket(self, request: web.Request) -> web.StreamResponse:
        self.ws_handshakes.append((request.path, dict(request.headers)))
        if self.ws_refused:
            return web.Response(status=503)
        protocols = () if self.ws_protocol is None else (self.ws_protocol,)
        response = web.WebSocketResponse(protocols=protocols)
        _ = await response.prepare(request)
        socket = _Socket(response)
        self._sockets.append(socket)
        writer = asyncio.create_task(self._ws_write(socket))
        try:
            async for message in response:
                if message.type is WSMsgType.TEXT:
                    self._ws_receive(socket, cast("str", message.data))
        finally:
            self._sockets.remove(socket)
            tasks = [writer, *socket.answering]
            for task in tasks:
                _ = task.cancel()
            _ = await asyncio.gather(*tasks, return_exceptions=True)
        return response

    @staticmethod
    async def _ws_write(socket: _Socket) -> None:
        """Send what `socket.outbox` gives, in order, until None closes it."""
        while (message := await socket.outbox.get()) is not None:
            if isinstance(message, bytes):
                await socket.response.send_bytes(message)
            else:
                await socket.response.send_str(message)
        _ = await socket.response.close()

    def _ws_receive(self, socket: _Socket, text: str) -> None:
        """Act on `text`, a message over `socket`, as RFC 8887 has it."""
        try:
            message = cast("JSON", json.loads(text))
        except ValueError:
            self.ws_received.append(text)
            socket.send(
                {
                    "@type": "RequestError",
                    "requestId": None,
                    "type": NOT_JSON,
                    "status": 400,
                    "detail": "The message isn't JSON.",
                }
            )
            return
        self.ws_received.append(message)
        match message.get("@type"):
            case "Request":
                task = asyncio.create_task(self._ws_answer(socket, message))
                socket.answering.add(task)
                task.add_done_callback(socket.answering.discard)
            case "WebSocketPushEnable":
                types = cast("list[str] | None", message["dataTypes"])
                if self._unpushable(types):
                    socket.send(
                        {
                            "@type": "RequestError",
                            "type": NOT_REQUEST,
                            "status": 400,
                            "detail": "invalid JMAP data type",
                        }
                    )
                    return
                socket.push_types = None if types is None else set(types)
                socket.pushing = True
                # What changed since the pushState it was given (RFC 8887, 4.3.5.2).
                since = cast("str | None", message.get("pushState"))
                if since is not None and int(since) < self.state:
                    self._ws_push(socket)
            case "WebSocketPushDisable":
                socket.pushing = False
            case _:
                socket.send(
                    {
                        "@type": "RequestError",
                        "requestId": message.get("id"),
                        "type": NOT_REQUEST,
                        "status": 400,
                    }
                )

    def _unpushable(self, types: list[str] | None) -> bool:
        """Whether the WebSocket can't push the changes of each of `types`."""
        can_push = self.ws_push_types
        return can_push is not None and not can_push.issuperset(types or can_push)

    async def _ws_answer(self, socket: _Socket, message: JSON) -> None:
        """Answer the Request `message`, over `socket`, once it is done."""
        self.ws_requests.append(message)
        request_id = cast("str", message["id"])
        if (reply := self.ws_reply) is not None:
            socket.send(reply(request_id))
            return
        body = {k: v for k, v in message.items() if k not in {"@type", "id"}}  # pyright: ignore[reportAny]
        answer = await self.answer(body)
        kind = "Response" if "methodResponses" in answer else "RequestError"
        socket.send({"@type": kind, "requestId": request_id, **answer})

    def _ws_push(self, socket: _Socket) -> None:
        """Push the notes' state over `socket`, if it pushes their changes."""
        if socket.pushing and (
            socket.push_types is None or "Note" in socket.push_types
        ):
            change = cast("JSON", json.loads(state_change(str(self.state))))
            socket.send({**change, "pushState": str(self.state)})

    @staticmethod
    async def _stream(
        response: web.StreamResponse, stream: _Stream, interval: float
    ) -> None:
        """Send `stream`'s changes, pinging after `interval` s of none, until ended."""
        while True:
            try:
                async with asyncio.timeout(
                    interval if interval and not stream.muted else None
                ):
                    change = await stream.queue.get()
            except TimeoutError:
                ping = json.dumps({"interval": interval})
                await response.write(f"event: ping\ndata: {ping}\n\n".encode())
                continue
            if change is None:
                return
            if stream.muted:
                continue
            await response.write(f"event: state\ndata: {change}\n\n".encode())
            if stream.close_after_state:
                return


@asynccontextmanager
async def serve(server: FakeJMAPServer) -> AsyncGenerator[str]:
    """Run `server` on 127.0.0.1 and give the URL of its session resource."""
    async with TestServer(server.app(), host="127.0.0.1") as http:
        try:
            yield str(http.make_url("/.well-known/jmap"))
        finally:
            server.hang_up()
            server.ws_drop()
            await server.settle()


@asynccontextmanager
async def connected(
    server: FakeJMAPServer, password: str = PASSWORD, *, reuse_client: bool = True
) -> AsyncGenerator[JMAPSession]:
    """Start and enter a session with the notes capability on `server`."""
    async with (
        serve(server) as endpoint,
        start_session(
            BasicLogin(EMAIL, password),
            NotesCapability,
            jmap_session_endpoint=endpoint,
            reuse_client=reuse_client,
        ) as session,
    ):
        yield session


class FakeOAuthServer:
    """
    An in-memory OAuth authorization server with one client, OAUTH_CLIENT.

    It publishes its metadata, and grants tokens by client credentials, by the
    password of EMAIL, by an authorization code with PKCE, by a device code and by
    a refresh token. `resource`, the JMAP server, takes each access token it grants
    from then on, until `revoke`. `authorize` stands in for the user's browser.

    A client that registers itself is given the ID of that one client, and its
    secret unless it asks to be a public one, which the client then is.
    """

    def __init__(self, resource: FakeJMAPServer) -> None:
        self.resource: FakeJMAPServer = resource
        self.base: str = ""
        """The URL the server runs at, once `serve_oauth` runs it."""
        self.path: str = ""
        """The path of the issuer, for one that isn't the server's root."""
        self.oidc: bool = False
        """Whether the metadata is only where OpenID Connect Discovery puts it."""
        self.metadata: JSON | None = None
        """What is published instead of `published`, when set."""
        self.public: bool = False
        """Whether the client is a public one, with no secret."""
        self.expires_in: float | None = 3600
        self.token_type: str = "Bearer"  # noqa: S105
        self.rotates: bool = True
        """Whether a refresh token is replaced each time it is used."""
        self.failure: tuple[int, str] | None = None
        """What the token endpoint answers instead, when set: a status and a body."""
        self.device: JSON | None = None
        """What the device authorization endpoint answers instead, when set."""
        self.polls: list[str] = []
        """The errors the next polls for a device code get, before one is granted."""
        self.requests: list[dict[str, str]] = []
        """The parameters of each request to the token endpoint."""
        self.credentials: list[str | None] = []
        """The Authorization header of each request to the token endpoint."""
        self.asked: list[dict[str, str]] = []
        """The query of each URL that `authorize` was given."""
        self.registrations: list[tuple[str | None, JSON]] = []
        """The Authorization header and the metadata of each registration asked for."""
        self.registration_token: str | None = None
        """The initial access token a registration needs, when set."""
        self.registered: JSON | None = None
        """What the registration endpoint answers a registration with, when set."""
        self.refresh_tokens: set[str] = set()
        """The refresh tokens that still work."""
        self._codes: dict[str, tuple[str, str]] = {}
        self._count: int = 0

    @property
    def issuer(self) -> str:
        return self.base + self.path

    def published(self) -> JSON:
        """Return the server's metadata (RFC 8414, section 2)."""
        return {
            "issuer": self.issuer,
            "authorization_endpoint": f"{self.base}/authorize",
            "token_endpoint": f"{self.base}/token",
            "device_authorization_endpoint": f"{self.base}/device",
            "registration_endpoint": f"{self.base}/register",
            "response_types_supported": ["code"],
            "code_challenge_methods_supported": ["S256"],
        }

    def app(self) -> web.Application:
        app = web.Application()
        _ = app.router.add_post("/token", self._token)
        _ = app.router.add_post("/device", self._device)
        _ = app.router.add_post("/register", self._register)
        _ = app.router.add_get("/{place:.*}", self._metadata)
        return app

    def revoke(self) -> None:
        """Have the JMAP server take none of the access tokens granted so far."""
        self.resource.tokens.clear()

    def authorize(self, url: str, *, deny: bool = False) -> str:
        """
        Do with `url` what the user and their browser do, and return where it ends.

        That is the redirect URI with a code, or with access_denied if they `deny`.
        """
        asked = dict(parse_qsl(urlsplit(url).query))
        self.asked.append(asked)
        assert asked["response_type"] == "code"
        assert asked["client_id"] == OAUTH_CLIENT
        assert asked["code_challenge_method"] == "S256"
        answer = {"state": asked["state"], "iss": self.issuer}
        if deny:
            answer |= {"error": "access_denied", "error_description": "They said no"}
        else:
            self._codes[code := self._next("code")] = (
                asked["code_challenge"],
                asked["redirect_uri"],
            )
            answer["code"] = code
        return f"{asked['redirect_uri']}?{urlencode(answer)}"

    def _next(self, kind: str) -> str:
        self._count += 1
        return f"{kind}-{self._count}"

    async def _metadata(self, request: web.Request) -> web.Response:
        place = (
            f"{self.path}/.well-known/openid-configuration"
            if self.oidc
            else f"/.well-known/oauth-authorization-server{self.path}"
        )
        if request.path != place:
            raise web.HTTPNotFound
        return web.json_response(
            self.published() if self.metadata is None else self.metadata
        )

    def _is_client(self, request: web.Request, form: dict[str, str]) -> bool:
        header = request.headers.get("Authorization")
        if self.public:
            return (
                header is None
                and form.get("client_id") == OAUTH_CLIENT
                and "client_secret" not in form
            )
        in_body = (form.get("client_id"), form.get("client_secret")) == (
            OAUTH_CLIENT,
            OAUTH_SECRET,
        )
        basic = encode_basic_auth(quote_plus(OAUTH_CLIENT), quote_plus(OAUTH_SECRET))
        return header == basic or (header is None and in_body)

    async def _register(self, request: web.Request) -> web.Response:
        header = request.headers.get("Authorization")
        metadata = cast("JSON", await request.json())
        self.registrations.append((header, metadata))
        if self.registration_token not in (
            None,
            (header or "").removeprefix("Bearer "),
        ):
            return _oauth_refusal("invalid_token", 401)
        if any("#" in uri for uri in metadata.get("redirect_uris", [])):  # pyright: ignore[reportAny]
            return _oauth_refusal("invalid_redirect_uri")
        method = cast(
            "str", metadata.get("token_endpoint_auth_method", "client_secret_basic")
        )
        self.public = method == "none"
        answer = {
            **metadata,
            "client_id": OAUTH_CLIENT,
            "client_id_issued_at": int(time.time()),
            "token_endpoint_auth_method": method,
        }
        if not self.public:
            answer |= {"client_secret": OAUTH_SECRET, "client_secret_expires_at": 0}
        return web.json_response(
            answer if self.registered is None else self.registered, status=201
        )

    async def _device(self, request: web.Request) -> web.Response:
        form = {key: str(value) for key, value in (await request.post()).items()}
        if not self._is_client(request, form):
            return _oauth_refusal("invalid_client", 401)
        if self.device is not None:
            return web.json_response(self.device)
        code = self._next("device")
        self._codes[code] = ("", "")
        return web.json_response(
            {
                "device_code": code,
                "user_code": "WDJB-MJHT",
                "verification_uri": f"{self.base}/activate",
                "verification_uri_complete": f"{self.base}/activate?code=WDJB-MJHT",
                "expires_in": 600,
                "interval": 0,
            }
        )

    async def _token(self, request: web.Request) -> web.Response:
        form = {key: str(value) for key, value in (await request.post()).items()}
        self.requests.append(form)
        self.credentials.append(request.headers.get("Authorization"))
        if self.failure is not None:
            status, body = self.failure
            return web.Response(status=status, text=body)
        if not self._is_client(request, form):
            return _oauth_refusal("invalid_client", 401)
        checks: dict[str, Callable[[dict[str, str]], str | None]] = {
            "client_credentials": lambda _: None,
            "password": self._password,
            "refresh_token": self._refresh,
            "authorization_code": self._code,
            DEVICE_CODE_GRANT: self._device_code,
        }
        check = checks.get(form.get("grant_type", ""))
        if check is None:
            return _oauth_refusal("unsupported_grant_type")
        if (error := check(form)) is not None:
            return _oauth_refusal(error)
        return self._grant(form)

    def _password(self, form: dict[str, str]) -> str | None:
        login = (form.get("username"), form.get("password"))
        return None if login == (EMAIL, PASSWORD) else "invalid_grant"

    def _refresh(self, form: dict[str, str]) -> str | None:
        token = form.get("refresh_token", "")
        if token not in self.refresh_tokens:
            return "invalid_grant"
        if self.rotates:
            self.refresh_tokens.discard(token)
        return None

    def _code(self, form: dict[str, str]) -> str | None:
        challenge, redirect_uri = self._codes.pop(form.get("code", ""), ("", ""))
        digest = hashlib.sha256(form.get("code_verifier", "").encode()).digest()
        proven = base64.urlsafe_b64encode(digest).rstrip(b"=").decode() == challenge
        same_uri = form.get("redirect_uri") == redirect_uri
        return None if proven and same_uri else "invalid_grant"

    def _device_code(self, form: dict[str, str]) -> str | None:
        code = form.get("device_code", "")
        if code not in self._codes:
            return "expired_token"
        if self.polls:
            return self.polls.pop(0)
        del self._codes[code]
        return None

    def _grant(self, form: dict[str, str]) -> web.Response:
        access = self._next("access")
        self.resource.tokens.add(access)
        answer: JSON = {"access_token": access, "token_type": self.token_type}
        if self.expires_in is not None:
            answer["expires_in"] = self.expires_in
        if "scope" in form:
            answer["scope"] = form["scope"]
        # The client itself needs no refresh token; one that is kept isn't sent again.
        kept = form["grant_type"] == "refresh_token" and not self.rotates
        if form["grant_type"] != "client_credentials" and not kept:
            self.refresh_tokens.add(refresh := self._next("refresh"))
            answer["refresh_token"] = refresh
        return web.json_response(answer, headers={"Cache-Control": "no-store"})


def _oauth_refusal(error: str, status: int = 400) -> web.Response:
    """Return an authorization server's answer to what it refuses, with `error`."""
    return web.json_response(
        {
            "error": error,
            "error_description": f"Refused: {error}",
            "error_uri": f"https://example.com/errors/{error}",
        },
        status=status,
    )


@asynccontextmanager
async def serve_oauth(server: FakeOAuthServer) -> AsyncGenerator[str]:
    """Run `server` on 127.0.0.1 and give its issuer, which its metadata is found by."""
    async with TestServer(server.app(), host="127.0.0.1") as http:
        server.base = str(http.make_url("/")).rstrip("/")
        yield server.issuer


async def eventually(condition: Callable[[], bool]) -> None:
    """Wait up to 5 seconds for `condition`, which jmapy's tasks make true."""
    async with asyncio.timeout(5):
        while not condition():  # noqa: ASYNC110  # jmapy's state has no event to wait on
            await asyncio.sleep(0.01)


class FakePage:
    """What FakeHTTP answers a GET with: a status and a body, or an error."""

    def __init__(
        self, url: str, status: int, body: bytes, error: Exception | None = None
    ) -> None:
        self.url: str = url
        self.status: int = status
        self._body: bytes = body
        self._error: Exception | None = error

    async def __aenter__(self) -> Self:
        if self._error is not None:
            raise self._error
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        pass

    @property
    def content(self) -> Self:
        return self

    async def read(self) -> bytes:
        return self._body


class FakeHTTP:
    """
    Stands in for aiohttp's ClientSession where start_session fetches the session.

    It answers the URLs that a local server can't: https on made-up hosts.
    """

    def __init__(
        self,
        pages: dict[str, tuple[int, JSON]],
        errors: dict[str, Exception] | None = None,
    ) -> None:
        self.pages: dict[str, tuple[int, JSON]] = pages
        self.errors: dict[str, Exception] = errors or {}
        """The URLs that fail to connect, with what they raise."""
        self.requested: list[str] = []
        self.middlewares: tuple[ClientMiddlewareType, ...] = ()
        self.options: dict[str, object] = {}
        """The other options the client was made with, such as its timeout."""

    def __call__(
        self, middlewares: tuple[ClientMiddlewareType, ...], **options: object
    ) -> Self:
        self.middlewares = middlewares
        self.options = options
        return self

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        pass

    def get(self, url: str, *, allow_redirects: bool) -> FakePage:
        assert allow_redirects
        self.requested.append(url)
        status, body = self.pages.get(url, (404, {}))
        return FakePage(url, status, json.dumps(body).encode(), self.errors.get(url))


class FakeDNS:
    """Answers jmapy's SRV queries with the records a test sets, as dnspython does."""

    def __init__(
        self,
        srv: list[str] | None = None,
        addresses: dict[str, list[str]] | None = None,
        *,
        authenticated: bool = True,
        truncated: bool = False,
    ) -> None:
        self.srv: list[str] = srv or []
        """SRV records as text, such as "10 5 8443 jmap.example.com."."""
        self.addresses: dict[str, list[str]] = addresses or {}
        """A records for the additional section, by name."""
        self.authenticated: bool = authenticated
        self.truncated: bool = truncated
        self.queries: list[tuple[str, str, str]] = []
        """Each query as (transport, name, nameserver)."""

    async def udp(self, query: dns.message.Message, where: str) -> dns.message.Message:
        self.queries.append(("udp", query.question[0].name.to_text(), where))
        return self._answer(query, truncated=self.truncated)

    async def tcp(self, query: dns.message.Message, where: str) -> dns.message.Message:
        self.queries.append(("tcp", query.question[0].name.to_text(), where))
        return self._answer(query, truncated=False)

    def _answer(
        self, query: dns.message.Message, *, truncated: bool
    ) -> dns.message.Message:
        response = dns.message.make_response(query)
        if self.srv:
            name = query.question[0].name
            response.answer.append(
                dns.rrset.from_text(name, 300, "IN", "SRV", *self.srv)
            )
        for host, addresses in self.addresses.items():
            response.additional.append(
                dns.rrset.from_text(host, 300, "IN", "A", *addresses)
            )
        if self.authenticated:
            response.flags |= dns.flags.AD
        if truncated:
            response.flags |= dns.flags.TC
        return response


def message(data: str, event: str = "state") -> MessageEvent:
    """Return a server-sent event of the type `event`, carrying `data`."""
    return MessageEvent(None, data, event, None, MultiDict[str](), [])


class FakeEventSource:
    """One push connection: yields the events a test sends it, in order."""

    def __init__(
        self, url: str, http_kwargs: dict[str, object], *, fails: bool = False
    ) -> None:
        self.url: str = url
        self.http_kwargs: dict[str, object] = http_kwargs
        self.events: asyncio.Queue[MessageEvent | None] = asyncio.Queue()
        self.closed: bool = False
        self.fails: bool = fails
        """Whether connecting fails, as it does when the server can't be reached."""

    def send(self, data: str) -> None:
        self.events.put_nowait(message(data))

    def ping(self, interval: float) -> None:
        """Ping, saying the seconds between pings are `interval`."""
        self.events.put_nowait(message(json.dumps({"interval": interval}), "ping"))

    def drop(self) -> None:
        """End the connection as a server that goes away does."""
        self.events.put_nowait(None)

    async def __aenter__(self) -> Self:
        if self.fails:
            msg = "Cannot connect"
            raise ClientConnectionError(msg)
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        self.closed = True

    async def __aiter__(self) -> AsyncIterator[MessageEvent]:
        while (event := await self.events.get()) is not None:
            yield event
        msg = "Disconnected"
        raise DisconnectionError(msg)


class FakeEventSources:
    """Stands in for aiosse's EventSource class, keeping every connection made."""

    def __init__(self) -> None:
        self.opened: list[FakeEventSource] = []
        self.failures: int = 0
        """How many of the next connections fail."""

    def __call__(self, url: str, **http_kwargs: object) -> FakeEventSource:
        source = FakeEventSource(url, http_kwargs, fails=self.failures > 0)
        self.failures = max(self.failures - 1, 0)
        self.opened.append(source)
        return source


class FakeKV:
    """
    A key-value store as redis-py's asyncio client serves it.

    It holds hashes, and runs the commands of pipeline() together.
    Text comes back as bytes, or as str with `decode_responses`, as the client's
    does. With `awaitable` False, commands answer at once, as a blocking client's do.
    """

    def __init__(
        self, *, decode_responses: bool = False, awaitable: bool = True
    ) -> None:
        self.decode_responses: bool = decode_responses
        self.awaitable: bool = awaitable
        self.hashes: dict[str, dict[str, str]] = {}
        self.transactions: list[tuple[bool, list[tuple[str, ...]]]] = []
        """Whether each pipeline was a transaction, and the commands it ran."""

    def _text(self, value: str | None) -> bytes | str | None:
        return value if value is None or self.decode_responses else value.encode()

    def _reply(self, value: object) -> object:
        if not self.awaitable:
            return value

        async def reply() -> object:
            return value

        return reply()

    def delete(self, *names: str) -> object:
        removed = sum(self.hashes.pop(name, None) is not None for name in names)
        return self._reply(removed)

    def hget(self, name: str, key: str, /) -> object:
        return self._reply(self._text(self.hashes.get(name, {}).get(key)))

    def hmget(self, name: str, keys: list[str], /) -> object:
        found = self.hashes.get(name, {})
        return self._reply([self._text(found.get(key)) for key in keys])

    def hgetall(self, name: str, /) -> object:
        return self._reply(
            {
                self._text(key): self._text(value)
                for key, value in self.hashes.get(name, {}).items()
            }
        )

    def pipeline(self, transaction: bool = True) -> "FakeKVPipeline":  # noqa: FBT002
        return FakeKVPipeline(self, transaction=transaction)


class FakeKVPipeline:
    """Commands queued for a FakeKV, run together by execute()."""

    def __init__(self, store: FakeKV, *, transaction: bool) -> None:
        self.store: FakeKV = store
        self.transaction: bool = transaction
        self.commands: list[tuple[str, ...]] = []

    def hset(self, name: str, key: str, value: str, /) -> Self:
        self.commands.append(("HSET", name, key, value))
        return self

    def hdel(self, name: str, /, *keys: str) -> Self:
        if not keys:
            # As Redis does.
            msg = "wrong number of arguments for 'hdel' command"
            raise ValueError(msg)
        self.commands.append(("HDEL", name, *keys))
        return self

    async def execute(self) -> list[object]:
        self.store.transactions.append((self.transaction, self.commands))
        for command, name, *rest in self.commands:
            fields = self.store.hashes.setdefault(name, {})
            if command == "HSET":
                fields[rest[0]] = rest[1]
            else:
                for key in rest:
                    _ = fields.pop(key, None)
            # As Redis does: a hash with no fields is no key.
            if not fields:
                del self.store.hashes[name]
        return [True] * len(self.commands)
