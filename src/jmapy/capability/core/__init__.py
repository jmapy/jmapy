# Copyright (c) 2026 Nathan Zilora
# SPDX-License-Identifier: MIT

"""
The core of JMAP (RFC 8620): urn:ietf:params:jmap:core, which every session has.

CoreCapability says which capabilities a request uses, holds it to the server's
limits and sends it; and has the server push state changes, to the repositories
and to the program. It does so through parts that each have their own module:

- transport: requests and blobs, as many at once as the server allows;
- websocket: the WebSocket (RFC 8887), carrying requests and pushes when there is one;
- eventsource: the event source, carrying the pushes that the WebSocket doesn't;
- listeners: the repositories and watchers that are told of each state change;
- subscriptions: the push subscriptions that the session counts on;
- push, webpush: the PushSubscription type, and reading what is pushed to one.
"""

from collections.abc import AsyncGenerator, AsyncIterator, Iterable, Mapping, Sized
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import TYPE_CHECKING, ClassVar, cast, override

from jmapy.capability.base import CapabilityType
from jmapy.capability.blob.blob import Blob
from jmapy.capability.core.core import Core
from jmapy.capability.core.eventsource import EventSourceConnection
from jmapy.capability.core.listeners import Listeners, type_name
from jmapy.capability.core.models import (
    CoreAccountSettings,
    CoreSessionSettings,
    UploadResponse,
)
from jmapy.capability.core.push import (
    PushKeyChange,
    PushKeys,
    PushSubscription,
    PushVerification,
    StateChange,
    read_push,
)
from jmapy.capability.core.subscriptions import Subscriptions
from jmapy.capability.core.transport import (
    OCTET_STREAM,
    TEN_MB,
    AsyncReadable,
    Transport,
)
from jmapy.capability.core.websocket import WebSocketConnection
from jmapy.errors import CapabilityNotSupportedError, JMAPYError, JMAPYLimitError
from jmapy.models import ID, JMAPResponse, SessionResponse
from jmapy.orm.base import AnyChain, DataType, MethodCall

if TYPE_CHECKING:
    from jmapy.session import JMAPSession

__all__ = (
    "OCTET_STREAM",
    "TEN_MB",
    "AsyncReadable",
    "Blob",
    "Core",
    "CoreAccountSettings",
    "CoreCapability",
    "CoreSessionSettings",
    "type_name",
)


class CoreCapability[S: JMAPSession](
    CapabilityType[S, CoreSessionSettings, CoreAccountSettings]
):
    URN: ClassVar[str] = "urn:ietf:params:jmap:core"
    DATA_TYPES: ClassVar[  # pyright: ignore[reportIncompatibleVariableOverride]
        tuple[type[Blob], type[Core], type[PushSubscription]]
    ] = (Blob, Core, PushSubscription)
    SessionInformation = CoreSessionSettings  # pyright: ignore[reportUnannotatedClassAttribute]
    AccountInformation = CoreAccountSettings  # pyright: ignore[reportUnannotatedClassAttribute]

    enable_sse: bool
    enable_ws: bool

    push_retry_delay: float = 1.0
    """
    Seconds to wait before connecting for pushes again, after a failure; and the
    least a failed renewal of a push subscription waits to be tried again.
    """
    push_retry_maximum: float = 60.0
    """The longest wait: it doubles with each failure in a row, up to this."""
    push_expiry_margin: float = 60.0
    """
    Seconds before a push subscription expires that it stops counting: the server
    stops pushing then by its own clock, which may be ahead.
    """
    push_renew_for: float = 7 * 24 * 60 * 60
    """
    Seconds from a renewal that it asks a push subscription to last; the server may
    keep it for less (see renew_push_subscriptions).
    """
    push_ping: int = 15
    """
    Seconds for the event source to ping after, when it has nothing else to send; 0
    for no pings. A connection that sends nothing for twice the interval it pings
    at is taken to be dead and made again: a connection can die without closing, and
    then pushes nothing. The server may ping at another interval than the one asked
    for, and says so; until it does, the wait is twice this, or a minute at least.
    Set it before the session connects.
    """
    push_close_after_state: bool = False
    """
    Whether the event source closes the connection after each state change, which
    is then made again at once (RFC 8620, section 7.3: closeafter=state). Some
    proxies hold the events of a long response back until it ends; this sends each
    change at once through them, for a connection per change. Set it before the
    session connects.
    """

    def __init__(self, session: S, *, enable_sse: bool = True) -> None:  # pyright: ignore[reportMissingSuperCall]
        self.session: S = session
        self.enable_sse = enable_sse
        """
        Whether the session connects to the server's event source for pushes, from
        when it is next entered. Without it, repositories ask the server for changes
        on every read, unless a push subscription counts (see is_pushed).
        """
        self.enable_ws = True
        """
        Whether the session keeps a WebSocket connection open to a server that has
        one (RFC 8887), from when it is next entered: requests go over it while it
        is open, and pushes too, in place of the event source's, if the server
        pushes over it. See WebSocketConnection.
        """
        self.listeners: Listeners = Listeners(session)
        self.subscriptions: Subscriptions = Subscriptions(session)
        self.websocket: WebSocketConnection = WebSocketConnection(
            session,
            heard=self.listeners.heard,
            wanted=lambda: self._listening,
            handover=self._hand_over,
        )
        self.event_source: EventSourceConnection = EventSourceConnection(
            session, heard=self.listeners.heard
        )
        self.transport: Transport = Transport(
            session, self.websocket, lambda: self.settings
        )
        self._listening: set[str] = set()
        """The types the server was last asked to push the changes of."""

    # What a request uses, and whether the server would take it.

    def urn_of(self, method_name: str) -> str:
        """
        Return the URN of the capability of the data type that `method_name` is of.

        JMAPYError if no capability of the session has the type.
        """
        return self._type_urn(method_name.split("/", 1)[0], method_name)

    def _type_urn(self, data_type: str, method_name: str) -> str:
        """Return the URN of the capability of `data_type`, which `method_name` uses."""
        try:
            return self.session.type_registry[data_type]
        except KeyError:
            msg = (
                f"No capability of this session has the data type {data_type!r}, "
                f"so it can't call {method_name}"
            )
            raise JMAPYError(msg) from None

    def capability_of(self, call: MethodCall) -> str:
        """
        Return the URN of the capability that `call`'s method is of.

        That is the one it names, or else its data type's. JMAPYError if the
        session hasn't it.
        """
        if call.capability is None:
            return self.urn_of(call.method_name)
        if call.capability not in self.session.capabilities:
            msg = (
                f"{call.method_name} is of the capability {call.capability}, which "
                "the session wasn't started with"
            )
            raise JMAPYError(msg)
        return call.capability

    def using_of(self, methods: AnyChain) -> list[str]:
        """
        Return the capabilities a request of `methods` uses, for its `using`.

        They are core's, always (RFC 8620 erratum 6606), each call's, and those of
        the data types the calls are about too, as Blob/lookup's. JMAPYError if
        the session hasn't one; CapabilityNotSupportedError if the server hasn't,
        as it would refuse the whole request.
        """
        using = {self.URN}
        for call in methods.calls:
            using.add(self.capability_of(call))
            using.update(self._type_urn(t, call.method_name) for t in call.refers_to)
        for urn in sorted(using):
            if not self.session.supports(urn):
                raise CapabilityNotSupportedError(urn)
        return sorted(using)

    @override
    def check_request(self, methods: AnyChain) -> None:
        """Raise if `methods` go over the server's limits: see check_limits."""
        self.check_limits(methods)

    def check_limits(self, methods: AnyChain) -> None:
        """
        Raise JMAPYLimitError if the server would refuse `methods` as too many.

        That is more calls than its maxCallsInRequest, or a /set of more objects
        than its maxObjectsInSet. Objects given by a result reference can't be
        counted until the server resolves them, so the server checks those.
        """
        settings = self.settings
        JMAPYLimitError.check(
            "maxCallsInRequest",
            settings.max_calls_in_request,
            len(methods.calls),
            "The number of calls in the request",
        )
        for call in methods.calls:
            if not call.method_name.endswith("/set"):
                continue
            # Only those given as they are: "#update" is a result reference.
            literal = (call.args.get(key) for key in ("create", "update", "destroy"))
            JMAPYLimitError.check(
                "maxObjectsInSet",
                settings.max_objects_in_set,
                sum(len(cast("Sized", objects)) for objects in literal if objects),
                f"The number of objects that {call.method_name} sets",
            )

    # Requests and blobs.

    async def make_request(
        self, methods: AnyChain, created_ids: Mapping[ID, ID] | None = None
    ) -> JMAPResponse:
        """
        Send the calls of `methods` in one request, and return the server's response.

        Over the WebSocket if it is open, and else over HTTP; once fewer requests
        are under way than the server's maxConcurrentRequests. `created_ids` are
        sent as its createdIds (RFC 8620, section 3.3). JMAPYLimitError, sending
        nothing, if it is larger than the server's maxSizeRequest.
        """
        body: dict[str, object] = {
            "using": self.using_of(methods),
            "methodCalls": [[*call[:3]] for call in methods.calls],
        }
        if created_ids is not None:
            body["createdIds"] = dict(created_ids)
        return await self.transport.request(body)

    async def upload_blob(
        self,
        stream: bytes | AsyncReadable,
        account_id: str,
        content_type: str = OCTET_STREAM,
    ) -> UploadResponse:
        """
        Upload `stream` to `account_id` as a blob of `content_type`.

        Once fewer uploads are under way than the server's maxConcurrentUpload.
        JMAPYLimitError if it is bytes, more than the server's maxSizeUpload: one
        read from a stream is left to the server to refuse.
        """
        return await self.transport.upload(stream, account_id, content_type)

    def download_blob(
        self,
        blob_id: str,
        account_id: str,
        chunk_size: int = TEN_MB,
        *,
        name: str | None = None,
        content_type: str | None = None,
    ) -> AsyncGenerator[bytes]:
        """
        Download the blob `blob_id` of `account_id`, in blocks of `chunk_size` bytes.

        The server sends it as `content_type`, and names it `name` for a browser to
        save it as (RFC 8620, section 6.2); they are application/octet-stream and
        the blob id unless given.
        """
        return self.transport.download(
            blob_id, account_id, chunk_size, name=name, content_type=content_type
        )

    # While the session runs.

    @asynccontextmanager
    async def lifespan(self) -> AsyncGenerator[None]:
        self._listening = self.listeners.wanted()
        if self.enable_ws:
            self.websocket.start()
        # For the types wanted already, if any: they may have been given before
        # the session was entered, or in an earlier run.
        self._hand_over()
        if self.enable_sse:
            self.event_source.start()

        # Stop the tasks however the session's block ends, an exception included.
        try:
            async with self.subscriptions.running():
                yield
        finally:
            await self.event_source.stop()
            # Only once the requests are answered, which the WebSocket may carry.
            await self.transport.idle()
            await self.websocket.stop()
            # Nothing more comes from the event source, nor through requests.
            self.listeners.end()

    def session_changed(self, old: SessionResponse) -> None:
        """
        Follow the session resource from `old` to the session's new one.

        Requests and uploads take the new limits of how many at once, and the
        event source and WebSocket connect again if their URLs changed. Push
        subscriptions made under another VAPID key than the new one count no more,
        and are told of (see push_key_changes). The repositories of an account that
        the session lists only now catch up on their next read.
        """
        self.transport.limits_changed()
        if old.event_source_url != self.session.sse_url:
            self.event_source.reconnect()
        self.websocket.session_changed()
        # With a new VAPID key, subscriptions made under the old one are made again.
        self.subscriptions.check_keys()
        # The server pushes the changes of an account from when it lists it (see
        # is_pushed), so those made just before then are yet to be caught up on.
        for repository in self.session.repositories():
            account = repository.account_id
            if account in self.session.accounts and account not in old.accounts:
                repository.mark_stale()

    # Pushes: which the server is asked for, and how they come.

    @property
    def push_connected(self) -> bool:
        """
        Whether the server pushes over the event source or the WebSocket now.

        While neither is connected, it pushes nothing over them.
        """
        return self.event_source.connected or self.websocket.pushing

    def is_pushed(self, type_name: str, account: ID | None = None) -> bool:
        """
        Whether the server pushes the changes of `type_name` to the session now.

        It does while the event source or WebSocket pushes, and while a verified push
        subscription of the type lasts, which receive_push is given the pushes of.
        A push to a subscription that doesn't reach receive_push goes unnoticed,
        until the subscription expires, which renewing it puts off (see
        renew_push_subscriptions).

        With `account`, it is whether it pushes those in that account, which it
        does only for the accounts the session lists. A server with the sharing
        extension lists the user's own, and those the user is subscribed to
        something in; it pushes nothing of the others it lets the user reach (RFC
        9670, section 1.4). In an account it lists, it may leave out the changes
        of what the user isn't subscribed to.
        """
        if account is not None and account not in self.session.accounts:
            return False
        return self.push_connected or self.subscriptions.pushes(type_name)

    async def listen_for(self, *events: str | DataType | type[DataType]) -> None:
        """
        Have the server push the changes of the types `events` too.

        They replace those that this was given before. The server pushes the
        changes of those, of the types of the session's repositories, and of those
        that state_changes is iterated over for.
        """
        self.listeners.own_types = {type_name(e) for e in events}
        self.update_listening()

    def update_listening(self) -> None:
        """
        Have the server push the changes of the types wanted now.

        Over the WebSocket if pushes are its to carry, and else over the event
        source, which connects again for them. With none wanted, the server
        goes on pushing those it was asked for last: there is nothing to ask for.
        """
        wanted = self.listeners.wanted()
        if not wanted or wanted == self._listening:
            return
        self._listening = wanted
        if not self.websocket.listen_for():
            self.event_source.listen_for(wanted)

    def _hand_over(self) -> None:
        """Have the event source push, unless pushes are the WebSocket's to carry."""
        carried = self.websocket.carrying
        self.event_source.listen_for(() if carried else self._listening)

    @asynccontextmanager
    async def state_changes(
        self, *types: str | type[DataType]
    ) -> AsyncGenerator[AsyncIterator[StateChange]]:
        """
        Give the state changes of `types`, or of every type, as the server tells them.

        `async with core.state_changes("Email") as changes: async for change in
        changes:` gives each StateChange, narrowed to `types`, that the event
        source, the WebSocket or receive_push is given from then on. The server
        pushes the changes of `types` meanwhile. Iterating ends when the block
        does, or the session stops. A change goes to the repositories first, so a
        read of one after hearing it gets the change.
        """
        watcher = self.listeners.watch(
            frozenset(type_name(t) for t in types) if types else None
        )
        self.update_listening()
        try:
            yield watcher
        finally:
            self.listeners.unwatch(watcher)
            self.update_listening()

    # Push subscriptions.

    @property
    def renew_push_subscriptions(self) -> bool:
        """
        Whether the session keeps the push subscriptions it counts on from expiring.

        On by default: halfway to each one's expiry, while the session runs, it asks
        the server to keep it push_renew_for seconds from then; a renewal that
        fails is tried again halfway to the expiry from then. It stops renewing one
        the server won't keep longer, or refuses to renew, and warns: make another
        before it expires. A subscription made to expire soon on purpose is renewed
        too, unless this is off.
        """
        return self.subscriptions.renew

    @renew_push_subscriptions.setter
    def renew_push_subscriptions(self, renew: bool) -> None:
        self.subscriptions.renew = renew

    @property
    def vapid_key(self) -> str | None:
        """
        The key the server signs what it pushes with (RFC 9749), if it has one.

        It is the P-256 public key, uncompressed, in base64url, as push services
        and the Push API of browsers take it: give it to a push service that asks
        for an application server key, to get a URL that takes only the server's
        pushes. None if the session resource gives none, or none that can be read.
        """
        return self.subscriptions.vapid_key

    def push_key_changes(
        self,
    ) -> AbstractAsyncContextManager[AsyncIterator[PushKeyChange]]:
        """
        Give each change of the server's VAPID key, with the subscriptions to remake.

        `async with core.push_key_changes() as changes: async for change in
        changes:` gives a PushKeyChange each time the session finds push
        subscriptions it made, or counts on, to be of a key the server no longer
        has (RFC 9749, section 5): when the session resource changes, or a
        subscription is made just as the key changes. Iterating ends when the block
        does, or the session stops. Each change is logged as a warning too.
        """
        return self.subscriptions.key_changes()

    async def receive_push(
        self, body: bytes, keys: PushKeys | None = None
    ) -> StateChange | PushVerification:
        """
        Act on `body`, a push to a push subscription's URL, and return it.

        `keys` are the subscription's, if it has them. A StateChange reaches the
        repositories, as one from the event source does. A PushVerification is
        answered by setting its code on its subscription, which the server needs
        before it pushes anything else there; JMAPYPushError if it refuses it.
        From then until it expires, the subscription counts as pushing the changes
        of its types (see is_pushed).
        """
        message = read_push(body, keys)
        if isinstance(message, StateChange):
            await self.listeners.heard(message)
        else:
            await self.subscriptions.verify(message)
        return message

    async def use_push_subscription(self, subscription_id: ID) -> bool:
        """
        Count on the push subscription `subscription_id`, verified before.

        That is one verified in an earlier run, or by another session of the login,
        whose pushes are now given to receive_push: until it expires, it counts as
        pushing the changes of its types (see is_pushed). Return False, counting on
        nothing, if the server has no such subscription or it isn't verified.
        """
        return await self.subscriptions.use(subscription_id)

    def note_push_changes(
        self,
        calls: Iterable[MethodCall],
        response: JMAPResponse,
        vapid_key: str | None,
    ) -> None:
        """
        Note what a request did to the push subscriptions, sent under `vapid_key`.

        One it destroyed counts no more; one it changed counts for its new types
        and expiry; one it made is noted as made under `vapid_key`, the server's
        VAPID key as the request was sent (see Subscriptions.note).
        """
        self.subscriptions.note(calls, response, vapid_key)
