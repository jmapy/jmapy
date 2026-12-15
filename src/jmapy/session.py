# Copyright (c) 2026 Nathan Zilora
# SPDX-License-Identifier: MIT

import asyncio
import logging
from collections import Counter, defaultdict
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Callable,
    Coroutine,
    Generator,
    Mapping,
)
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager
from types import MappingProxyType, TracebackType
from typing import (
    Any,
    Literal,
    NamedTuple,
    Protocol,
    Self,
    cast,
    get_origin,
    override,
)
from urllib.parse import urljoin
from weakref import WeakValueDictionary

import dns.asyncquery
import dns.flags
import dns.message
import dns.rdatatype
from aiohttp import BaseConnector, ClientError, ClientSession, ClientTimeout
from aiohttp.client import DEFAULT_TIMEOUT
from aiohttp.client_middlewares import ClientMiddlewareType
from pydantic import BaseModel, ValidationError

from jmapy.auth import AccountAuthProtocol
from jmapy.capability.base import CapabilityType
from jmapy.capability.core import OCTET_STREAM, AsyncReadable, CoreCapability
from jmapy.capability.core.models import UploadResponse
from jmapy.capability.core.push import (
    PushKeyChange,
    PushKeys,
    PushVerification,
    StateChange,
)
from jmapy.errors import (
    CapabilityNotSupportedError,
    JMAPYError,
    JMAPYSessionError,
)
from jmapy.models import ID, Account, JMAPResponse, SessionResponse
from jmapy.orm.base import (
    DEFAULT,
    DEFAULT_ACCOUNT,
    DataType,
    MethodCall,
    MethodChain,
    Reference,
)
from jmapy.repository import CachableDataType, Cache, Repository
from jmapy.response import Response

_logger = logging.getLogger(__name__)

WELL_KNOWN_ENDPOINT = "/.well-known/jmap"


def _type_name(data_type: type[Any]) -> str:
    return cast("str", getattr(data_type, "__data_type_name__", data_type.__name__))


class DataTypeWithBlob(Protocol):
    blob_id: Reference[Any, ID]


def _http_client(
    middleware: ClientMiddlewareType,
    timeout: ClientTimeout | None,
    connector: BaseConnector | None,
) -> ClientSession:
    """Return a new HTTP client; one given a connector shares it, never closing it."""
    return ClientSession(
        middlewares=(middleware,),
        timeout=DEFAULT_TIMEOUT if timeout is None else timeout,
        connector=connector,
        connector_owner=connector is None,
    )


class JMAPSession:
    def __init__(
        self,
        auth: AccountAuthProtocol,
        session_values: SessionResponse,
        *capabilities: type[CapabilityType[Self, Any, Any]],
        reuse_client: bool = True,
        timeout: ClientTimeout | None = None,
        connector: BaseConnector | None = None,
        session_url: str | None = None,
        overwrite_session: Mapping[str, Any] | None = None,
        enable_sse: bool = True,
        enable_ws: bool = True,
        accept_language: str | None = None,
    ) -> None:
        self.accept_language: str | None = accept_language
        """
        The languages to have the server write its error descriptions in, as an
        Accept-Language header gives them (`"de, en;q=0.5"`), on each API request
        (RFC 8620, section 3.8). The server's own choice when None.
        """
        self.overwrite_session: Mapping[str, Any] | None = overwrite_session
        """
        Values that replace the session resource's, by field name, each time; those of
        `capabilities` replace or add one capability each, keeping the others.
        """
        self._values: SessionResponse = self._overwritten(session_values)
        self.session_url: str | None = session_url
        """
        Where the session resource came from. It is fetched again from there when
        a response's sessionState says that it changed (RFC 8620, section 3.4); with
        none, the session keeps the resource it was given.
        """
        self._refetching: asyncio.Lock = asyncio.Lock()
        self._refetched_for: str | None = None
        """The last sessionState that the session resource was fetched again for."""
        self.auth: AccountAuthProtocol = auth
        self.timeout: ClientTimeout | None = timeout
        """
        The timeouts of every HTTP request but the push stream's; aiohttp's (five
        minutes in all) when None. Prefer limits on connecting and reading to a
        total, which would cut off long blob downloads.
        """
        self.connector: BaseConnector | None = connector
        """
        A connection pool for this session's HTTP clients to share with others, such
        as every session of a pool of them; it is left open when the session ends.
        """
        self.reuse_client: bool = reuse_client
        """
        Share one HTTP client, and so its pool of keep-alive connections, between
        every request made while the session runs, instead of opening (and
        TLS-handshaking) a new connection for each request. Set it before entering
        the session; it takes effect from the next `async with session`.
        """
        self._client: ClientSession | None = None
        self._setting_cache: dict[str | tuple[str, str], BaseModel] = {}
        self.capabilities: dict[str, CapabilityType[Self, Any, Any]] = {
            capability.URN: capability(self) for capability in capabilities
        }
        if CoreCapability.URN not in self.capabilities:
            self.capabilities[CoreCapability.URN] = CoreCapability(self)
        self.core.enable_sse = enable_sse
        self.core.enable_ws = enable_ws

        self.type_registry: dict[str, str] = {}
        self._running: AsyncExitStack | None = None
        self._repositories: dict[str, WeakValueDictionary[str, Repository[Any]]] = {}

        for capability in self.capabilities.values():
            self.type_registry.update(
                dict.fromkeys(
                    (
                        getattr(d, "__data_type_name__", d.__name__)
                        for d in capability.DATA_TYPES
                    ),
                    capability.URN,
                )
            )

    @property
    def client(self) -> ClientSession:
        """A new authenticated HTTP client, owned (and closed) by the caller."""
        return _http_client(self.auth.middleware, self.timeout, self.connector)

    @asynccontextmanager
    async def http_client(self) -> AsyncGenerator[ClientSession]:
        """
        Lend the HTTP client for one request.

        While the session runs with `reuse_client`, that is its shared client, left
        open for the next request. Otherwise it is a new client, closed afterwards.
        """
        if self._client is not None:
            yield self._client
            return
        async with self.client as client:
            yield client

    async def _close_client(self) -> None:
        if self._client is not None:
            client, self._client = self._client, None
            await client.close()

    async def __aenter__(self) -> Self:
        if self._running:
            msg = "JMAP Session is already running, cannot start again."
            raise RuntimeError(msg)

        if self.reuse_client:
            self._client = self.client
        # Running as they start, so that requests serve them; core first, so that it
        # serves the others as they start and, stopping last, as they stop.
        self._running = running = AsyncExitStack()
        try:
            for capability in [
                self.core,
                *(c for c in self.capabilities.values() if c is not self.core),
            ]:
                await running.enter_async_context(capability.lifespan())
        except BaseException:
            # Stop those that did start, so that their tasks don't outlive this.
            self._running = None
            try:
                await running.aclose()
            finally:
                await self._close_client()
            raise

        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> Literal[False]:
        try:
            # In reverse, each even if another fails to stop; and still running
            # meanwhile, for their last requests.
            if self._running is not None:
                _ = await self._running.__aexit__(exc_type, exc_val, exc_tb)
        finally:
            self._running = None
            # Only after the capabilities have stopped: their last requests use it.
            await self._close_client()
        return False

    def _overwritten(self, values: SessionResponse) -> SessionResponse:
        if self.overwrite_session is None:
            return values
        update = dict(self.overwrite_session)
        if "capabilities" in update:
            # Such as another URL for the WebSocket, keeping the limits and the rest.
            update["capabilities"] = values.capabilities | update["capabilities"]
        return values.model_copy(update=update)

    async def refetch(self) -> None:
        """
        Fetch the session resource again, from session_url.

        A session does so itself when a response says the resource changed; then
        its settings, accounts and URLs are the new ones, and the core capability
        follows its new limits and event source. JMAPYSessionError if the server
        doesn't give it; ValueError if the session has no session_url.
        """
        if self.session_url is None:
            msg = "This session has no session_url to fetch its session resource from"
            raise ValueError(msg)
        async with self.http_client() as client:
            values, _ = await _fetch_session_resource(client, [self.session_url])
        old, self._values = self._values, self._overwritten(values)
        # Read again from the new resource.
        self._setting_cache.clear()
        self.core.session_changed(old)

    async def _note_session_state(self, session_state: str) -> None:
        """Fetch the session resource again if `session_state` says it changed."""
        if self.session_url is None:
            return
        # One at a time, so that requests that come back together fetch it once.
        async with self._refetching:
            if session_state in {self.state, self._refetched_for}:
                return
            # Once for each state, should the resource never give the state that
            # responses do: a request each would double them.
            self._refetched_for = session_state
            try:
                await self.refetch()
            except (JMAPYSessionError, ValidationError) as error:
                _logger.warning(
                    (
                        "Couldn't fetch the changed session resource from %s, so "
                        "this session's may be out of date: %r"
                    ),
                    self.session_url,
                    error,
                )

    @property
    def core(self) -> CoreCapability[Self]:
        return self.capabilities[CoreCapability.URN]  # pyright: ignore[reportReturnType]

    def capability[C: CapabilityType[Any, Any, Any]](
        self, kind: Callable[[Self], C]
    ) -> C:
        """
        Return the capability of the class `kind` that the session was started with.

        It is typed as that class, for what a capability has of its own, such as
        PrincipalsCapability's `owner`; `session.capabilities` gives each only as
        a CapabilityType. JMAPYError if the session wasn't started with it.
        """
        # Typed as what makes the capability of a session, which its class is, so
        # that the result is the capability of this session's type, not of any.
        of_type = cast("type[C]", get_origin(kind) or kind)
        found = self.capabilities.get(of_type.URN)
        if not isinstance(found, of_type):
            msg = f"The session wasn't started with {of_type.__name__}"
            raise JMAPYError(msg)
        return found

    @property
    def state(self) -> str:
        return self._values.state

    @property
    def api_url(self) -> str:
        return self._values.api_url

    @property
    def sse_url(self) -> str:
        return self._values.event_source_url

    @property
    def upload_url(self) -> str:
        return self._values.upload_url

    @property
    def download_url(self) -> str:
        return self._values.download_url

    @property
    def username(self) -> str:
        """The user the session is for, as the server names them."""
        return self._values.username

    @property
    def accounts(self) -> Mapping[ID, Account]:
        """
        The accounts the user can reach, by id, read-only.

        Each has its name, whether it is the user's own or read-only, and the
        capabilities it has (RFC 8620, section 2).
        """
        return MappingProxyType(self._values.accounts)

    def supports(self, capability: str | type[CapabilityType[Any, Any, Any]]) -> bool:
        """
        Whether the server supports `capability`, as its session resource says.

        It does if the resource names it among the server's capabilities, or an
        account's: some servers name their own only in their accounts, as
        Stalwart does urn:stalwart:jmap, and still take it in `using`.
        """
        urn = capability if isinstance(capability, str) else capability.URN
        return urn in self._values.capabilities or any(
            urn in account.account_capabilities
            for account in self._values.accounts.values()
        )

    def primary_account(
        self, capability: str | type[CapabilityType[Any, Any, Any]]
    ) -> ID | None:
        """
        Return the account that the server uses by default for `capability`.

        That is None when the server names none, as it may (RFC 8620, section 2).
        """
        urn = capability if isinstance(capability, str) else capability.URN
        return self._values.primary_accounts.get(urn)

    def setting[T: BaseModel](
        self, urn: str, model: type[T], account: str | None = None
    ) -> T:
        """
        Return the settings of the capability `urn`, read as `model`.

        They are the session's, or with `account` that account's: an account may
        have a capability the session doesn't list, such as
        urn:ietf:params:jmap:principals:owner. CapabilityNotSupportedError if the
        session, or the account, hasn't it.
        """
        key = urn if account is None else (urn, account)

        if key not in self._setting_cache:
            if account is None:
                values = self._values.capabilities.get(urn)
            else:
                found = self._values.accounts.get(account)
                values = None if found is None else found.account_capabilities.get(urn)
            if values is None:
                raise CapabilityNotSupportedError(urn, account)
            self._setting_cache[key] = model.model_validate(values)

        return self._setting_cache[key]  # pyright: ignore[reportReturnType]

    async def execute[*Ts](
        self,
        chain: "MethodChain[*Ts]",
        *,
        created_ids: Mapping[ID, ID] | None = None,
    ) -> Response[*Ts]:
        """
        Send the calls of `chain` in one request, and return the server's response.

        `created_ids` are the ids of records an earlier request made, by their
        creation ids, for this one's calls to refer to as "#creationId" (RFC 8620,
        section 3.3); the server then answers with them and those this request
        makes, as the response's created_ids.

        ValueError if two calls of `chain` have one call id, as when one chain is
        put in another twice: their responses couldn't be told apart.
        JMAPYLimitError if the request goes over one of the server's limits, and
        CapabilityNotSupportedError if it uses a capability the server or the
        account hasn't: it is not sent.
        """
        if self._running is None:
            msg = "This JMAP session has not started, unable to execute request."
            raise RuntimeError(msg)

        repeated = [
            call_id
            for call_id, count in Counter(call.call_id for call in chain.calls).items()
            if count > 1
        ]
        if repeated:
            msg = (
                f"The call ids {repeated} are each in the chain more than once, so "
                "their responses couldn't be told apart: build each call anew, "
                "instead of reusing one chain"
            )
            raise ValueError(msg)
        for call in chain.calls:
            for key, value in call.args.items():  # pyright: ignore[reportAny]
                if isinstance(value, DEFAULT_ACCOUNT):
                    call.args[key] = self._default_account(call)
        # Only the capabilities the request uses, which the session and the server
        # must have: core's always, and the others in the order of their URNs.
        using = self.core.using_of(chain)
        for urn in using:
            self.capabilities[urn].check_request(chain)

        # The VAPID key that subscriptions the request makes are made under.
        vapid_key = self.core.vapid_key
        jmap_resp = await self.core.make_request(chain, created_ids)
        # So that the program's own changes show in its next read of a repository.
        await self._note_states(jmap_resp)
        # And that its changes to the push subscriptions counted on count.
        self.core.note_push_changes(chain.calls, jmap_resp, vapid_key)
        await self._note_session_state(jmap_resp.session_state)
        return Response(jmap_resp, tuple(chain.calls), self)

    def _default_account(self, call: MethodCall) -> ID:
        """Return the primary account of the capability that `call` is of."""
        capability = self.core.capability_of(call)
        if not self.supports(capability):
            # Rather than a want of a primary account, the reason it has none.
            raise CapabilityNotSupportedError(capability)
        account = self.primary_account(capability)
        if account is None:
            msg = (
                f"The server names no primary account for {capability}: give "
                f"{call.method_name} the account to call it in"
            )
            raise ValueError(msg)
        return account

    async def add_repo[T: CachableDataType](
        self,
        data_type: type[T],
        account: ID | DEFAULT_ACCOUNT = DEFAULT,
        *,
        cache: Cache[T] | None = None,
    ) -> Repository[T]:
        """
        Keep a copy of the objects of `data_type` in `account`, current for reads.

        `account` is the primary account of the type's capability unless given.
        The copy is kept in `cache`, or in memory. There is one repository for a
        type and account at a time, kept until the program lets go of it.
        """
        name = _type_name(data_type)
        if isinstance(account, DEFAULT_ACCOUNT):
            primary = self.primary_account(self.type_registry[name])
            if primary is None:
                msg = (
                    f"The server names no primary account for {name}: "
                    "give add_repo the account to keep a copy of"
                )
                raise ValueError(msg)
            account = primary

        repositories = self._repositories.setdefault(account, WeakValueDictionary())
        if name in repositories:
            msg = (
                f"'{name}' already has a repository for account "
                f"{account}. Only one repository can exist per account per type."
            )
            raise ValueError(msg)

        repository = Repository[T](self, data_type, account, cache)
        repositories[name] = repository
        self.core.update_listening()

        return repository

    def repository(
        self, data_type: type[DataType] | str, account: ID | DEFAULT_ACCOUNT = DEFAULT
    ) -> Repository[Any] | None:
        """Return the repository of `data_type` in `account`, if there is one."""
        name = data_type if isinstance(data_type, str) else _type_name(data_type)
        if isinstance(account, DEFAULT_ACCOUNT):
            capability = self.type_registry.get(name)
            if (
                capability is None
                or (found := self.primary_account(capability)) is None
            ):
                return None
            account = found
        repositories = self._repositories.get(account)
        return None if repositories is None else repositories.get(name)

    def repositories(self) -> list[Repository[Any]]:
        """Return every repository this session keeps current."""
        return [
            repository
            for types in self._repositories.values()
            for repository in types.values()
        ]

    async def _note_states(self, response: JMAPResponse) -> None:
        """Tell the repositories of objects that `response` changed their state."""
        for name, data, _ in response.method_responses:
            data_type, _, method = name.rpartition("/")
            account, state = data.get("accountId"), data.get("newState")
            # Never failing a request for it, whatever the server answered.
            if not (
                method in {"set", "copy"}
                and isinstance(account, str)
                and isinstance(state, str)
            ):
                continue
            if (repository := self.repository(data_type, account)) is not None:
                await repository.new_state(state)

    async def upload(
        self,
        stream: bytes | AsyncReadable,
        account_id: str | DEFAULT_ACCOUNT = DEFAULT,
        *,
        content_type: str = OCTET_STREAM,
    ) -> UploadResponse:
        """
        Upload `stream` to `account_id` as a blob of `content_type`.

        The server keeps the type with the blob (RFC 8620, section 6.1); the
        response gives the blob's id, size and type. JMAPYLimitError if it is bytes,
        more than the server's maxSizeUpload.
        """
        if isinstance(account_id, DEFAULT_ACCOUNT):
            account_count = Counter(self._values.primary_accounts.values())
            upload_account = account_count.most_common(1)[0][0]
        else:
            upload_account = account_id

        return await self.core.upload_blob(stream, upload_account, content_type)

    def download(
        self,
        blob_id: str | DataTypeWithBlob,
        account_id: str | DEFAULT_ACCOUNT = DEFAULT,
        *,
        name: str | None = None,
        content_type: str | None = None,
    ) -> AsyncGenerator[bytes]:
        """
        Download the blob `blob_id` of `account_id`, in blocks.

        The server sends it as `content_type`, and names it `name` (RFC 8620, section
        6.2); they are application/octet-stream and the blob id unless given.
        """
        if isinstance(account_id, DEFAULT_ACCOUNT):
            account_count = Counter(self._values.primary_accounts.values())
            download_account = account_count.most_common(1)[0][0]
        else:
            download_account = account_id

        return self.core.download_blob(
            blob_id if isinstance(blob_id, str) else blob_id.blob_id,
            download_account,
            name=name,
            content_type=content_type,
        )

    def state_changes(
        self, *types: str | type[DataType]
    ) -> AbstractAsyncContextManager[AsyncIterator[StateChange]]:
        """
        Give the state changes of `types`, or of every type, as the server tells them.

            async with session.state_changes(EmailDelivery) as changes:
                async for change in changes:
                    ...

        Each StateChange, narrowed to `types`, comes from the event source or from
        receive_push, from when the block starts; iterating ends when the block does,
        or the session stops. The event source pushes the changes of `types`
        meanwhile, besides those of the repositories. A type need not have a
        repository: this hears those that only push, too.
        """
        return self.core.state_changes(*types)

    async def receive_push(
        self, body: bytes, keys: PushKeys | None = None
    ) -> StateChange | PushVerification:
        """
        Act on `body`, the body of a POST to a push subscription's URL, and return it.

        Give it each one the server pushes there, with the subscription's `keys` if
        it was made with them. A StateChange reaches the session's repositories, as
        one from its event source does. A PushVerification is answered by setting
        its code on its subscription, which the server needs before it pushes
        anything else. JMAPYPushError if it can't be read, or the code is refused.

        From then until the subscription expires, the repositories of its types
        take what is given here to be every change: they ask the server only once
        told of one. A push that never gets here goes unnoticed until it expires.
        """
        return await self.core.receive_push(body, keys)

    @property
    def vapid_key(self) -> str | None:
        """
        The key the server signs what it pushes with (RFC 9749), if it has one.

        Give it to a push service that asks for an application server key, to get
        a URL to make a push subscription to. See CoreCapability.vapid_key.
        """
        return self.core.vapid_key

    def push_key_changes(
        self,
    ) -> AbstractAsyncContextManager[AsyncIterator[PushKeyChange]]:
        """
        Give each change of the server's VAPID key, with the subscriptions to remake.

            async with session.push_key_changes() as changes:
                async for change in changes:
                    ...  # make change.subscriptions again with change.key

        When the server changes the key it signs pushes with, push subscriptions
        made under the old one must be made again (RFC 9749, section 5): the
        server destroys them, and a push service bound to the old key refuses
        what it pushes. Each PushKeyChange names those the session made, or
        counts on, which it no longer counts on. Iterating ends when the block
        does, or the session stops.
        """
        return self.core.push_key_changes()

    async def use_push_subscription(self, subscription_id: ID) -> bool:
        """
        Count on a push subscription verified before, as receive_push counts on one.

        That is one verified in an earlier run, whose pushes now reach receive_push.
        Return False if the server has no such subscription, or it isn't verified.
        """
        return await self.core.use_push_subscription(subscription_id)


class SRV(NamedTuple):
    host: str
    port: int
    priority: int
    weight: int
    hostname: str


# The following code was taken from the srvlookup project.
# https://github.com/gmr/srvlookup

"""
License
-------
Copyright (c) 2014-2022, Gavin M. Roy, AWeber Communications.
All rights reserved.

Redistribution and use in source and binary forms, with or without modification,
are permitted provided that the following conditions are met:

 * Redistributions of source code must retain the above copyright notice, this
   list of conditions and the following disclaimer.
 * Redistributions in binary form must reproduce the above copyright notice,
   this list of conditions and the following disclaimer in the documentation
   and/or other materials provided with the distribution.
 * Neither the name of the copyright holder nor the names of its contributors may
   be used to endorse or promote products derived from this software without
   specific prior written permission.

THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS" AND
ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE IMPLIED
WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE ARE DISCLAIMED.
IN NO EVENT SHALL THE COPYRIGHT HOLDER OR CONTRIBUTORS BE LIABLE FOR ANY DIRECT,
INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR CONSEQUENTIAL DAMAGES (INCLUDING,
BUT NOT LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR SERVICES; LOSS OF USE,
DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER CAUSED AND ON ANY THEORY OF
LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY, OR TORT (INCLUDING NEGLIGENCE
OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE OF THIS SOFTWARE, EVEN IF
ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.
"""


def _build_resource_to_address_map(answer: dns.message.Message) -> dict[str, list[str]]:
    """
    Return a dictionary that maps resource name to address.

    The response from any DNS query is a list of answer records and
    a list of additional records that may be useful.  In the case of
    SRV queries, the answer section contains SRV records which contain
    the service weighting information and a DNS resource name which
    requires further resolution.  The additional records segment may
    contain A records for the resources.  This function collects them
    into a dictionary that maps resource name to an array of addresses.

    """
    mapping = defaultdict[str, list[str]](list)
    for resource in answer.additional:
        target = resource.name.to_text()
        mapping[target].extend(
            record.address  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType]
            for record in resource.items  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
            if record.rdtype == dns.rdatatype.A  # pyright: ignore[reportUnknownMemberType]
        )
    return mapping


def _build_result_set(answer: dns.message.Message) -> list[SRV]:
    """Return a list of SRV instances for a DNS answer."""
    resource_map = _build_resource_to_address_map(answer)
    result_set: list[SRV] = []
    for resource in answer.answer[0]:  # pyright: ignore[reportUnknownVariableType]
        target = resource.target.to_text()  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        if target in resource_map:
            result_set.extend(
                SRV(
                    address,
                    resource.port,  # pyright: ignore[reportUnknownMemberType]
                    resource.priority,  # pyright: ignore[reportUnknownMemberType]
                    resource.weight,  # pyright: ignore[reportUnknownMemberType]
                    target.strip("."),  # pyright: ignore[reportUnknownMemberType]
                )
                for address in resource_map[target]
            )
        else:
            result_set.append(
                SRV(
                    target.rstrip("."),  # pyright: ignore[reportUnknownMemberType]
                    resource.port,  # pyright: ignore[reportUnknownMemberType]
                    resource.priority,  # pyright: ignore[reportUnknownMemberType]
                    resource.weight,  # pyright: ignore[reportUnknownMemberType]
                    target.strip("."),  # pyright: ignore[reportUnknownMemberType]
                )
            )
    return result_set


# End of srvlookup


async def _lookup_srv(
    hostname: str,
    nameserver: str,
    service: str = "jmap",
    transport: str = "tcp",
    *,
    allow_insecure: bool = False,
) -> list[SRV]:
    request = dns.message.make_query(
        f"_{service}._{transport}.{hostname}", dns.rdatatype.SRV, want_dnssec=True
    )
    response = await dns.asyncquery.udp(request, nameserver)

    if response.flags & dns.flags.TC:
        response = await dns.asyncquery.tcp(request, nameserver)

    # No records, so the domain's well-known URL is asked instead.
    if not response.answer:
        return []

    if not allow_insecure and not (response.flags & dns.flags.AD):
        return []

    servers = _build_result_set(response)

    return [*sorted(servers, key=lambda r: (r.priority, -r.weight, r.host))]


class SessionStart[S: JMAPSession](Coroutine[Any, Any, S]):
    """
    A session on its way, as start_session returns it.

    Enter it, `async with start_session(...) as session:`, to start the session and
    run it for the block; or await it for the session, to enter when it suits. Being
    a coroutine, it also goes to asyncio.run, create_task and the like.
    """

    def __init__(self, start: Coroutine[Any, Any, S]) -> None:
        self._start: Coroutine[Any, Any, S] = start
        self._session: S | None = None

    @override
    def send(self, value: object, /) -> object:
        return self._start.send(value)  # pyright: ignore[reportAny]

    @override
    def throw(self, *args: Any) -> object:  # pyright: ignore[reportAny]
        return self._start.throw(*args)  # pyright: ignore[reportAny]

    @override
    def close(self) -> None:
        self._start.close()

    @override
    def __await__(self) -> Generator[Any, None, S]:
        return self._start.__await__()

    async def __aenter__(self) -> S:
        self._session = await self._start
        return await self._session.__aenter__()

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> Literal[False]:
        assert self._session is not None  # Python exits only what it entered
        return await self._session.__aexit__(exc_type, exc_val, exc_tb)


async def _load_session_resource(
    auth_provider: AccountAuthProtocol,
    jmap_session_endpoint: str | None,
    nameserver: str,
    *,
    allow_insecure_srv_lookup: bool,
    client_timeout: ClientTimeout | None,
    connector: BaseConnector | None,
) -> tuple[SessionResponse, str]:
    """
    Find the server, and return its session resource with absolute URLs.

    Return the URL that gave it too, before any redirect: where to fetch it again.
    """
    servers: list[str] = []
    if jmap_session_endpoint is not None:
        servers = [jmap_session_endpoint]
    elif auth_provider.domain is None:
        msg = (
            "The login names no domain to find the JMAP server by: "
            "give start_session its jmap_session_endpoint"
        )
        raise ValueError(msg)
    else:
        _servers = await _lookup_srv(
            auth_provider.domain,
            nameserver=nameserver,
            allow_insecure=allow_insecure_srv_lookup,
        )
        # Once each: a target with several addresses comes up once for each.
        servers = list(
            dict.fromkeys(
                f"https://{s.hostname}:{s.port}" + WELL_KNOWN_ENDPOINT for s in _servers
            )
        )

    if not servers:
        servers = [f"https://{auth_provider.domain}" + WELL_KNOWN_ENDPOINT]

    async with _http_client(
        auth_provider.middleware, client_timeout, connector
    ) as client:
        return await _fetch_session_resource(client, servers)


async def _fetch_session_resource(
    client: ClientSession, servers: list[str]
) -> tuple[SessionResponse, str]:
    """
    Return the session resource of the first of `servers` to give it.

    Return that server's URL with it. JMAPYSessionError if none gives it.
    """
    attempts: list[tuple[str, int | Exception]] = []
    data: bytes | None = None
    answered_at = ""
    used = ""

    for server in servers:
        try:
            async with client.get(server, allow_redirects=True) as resp:
                attempts.append((server, resp.status))
                if resp.status != 200:
                    continue
                data = await resp.content.read()
                answered_at = str(resp.url)
                used = server
        except (ClientError, TimeoutError) as exc:
            attempts.append((server, exc))
        else:
            # The servers come in the order the SRV records prefer them.
            break

    if data is None:
        raise JMAPYSessionError(attempts)

    values = SessionResponse.model_validate_json(data, strict=False)
    # A server may give its URLs relative to the session resource, as Stalwart does
    # ("/jmap/"); they are relative to where the session resource came from.
    values = values.model_copy(
        update={
            "api_url": urljoin(answered_at, values.api_url),
            "download_url": urljoin(answered_at, values.download_url),
            "upload_url": urljoin(answered_at, values.upload_url),
            "event_source_url": urljoin(answered_at, values.event_source_url),
        }
    )
    return values, used


def start_session[S: JMAPSession](
    auth_provider: AccountAuthProtocol,
    *capabilities: type[CapabilityType[S, Any, Any]],
    jmap_session_endpoint: str | None = None,
    nameserver: str = "1.1.1.1",
    allow_insecure_srv_lookup: bool = False,
    session_cls: type[S] = JMAPSession,
    reuse_client: bool = True,
    overwrite_session: Mapping[str, Any] | None = None,
    timeout: ClientTimeout | None = None,
    connector: BaseConnector | None = None,
    enable_sse: bool = True,
    enable_ws: bool = True,
    accept_language: str | None = None,
) -> SessionStart[S]:
    """
    Start a session as `auth_provider`, with `capabilities` besides the core one.

    The session resource comes from `jmap_session_endpoint`; without one, from the
    servers that the SRV record of the login's domain names, or else from the
    domain's well-known URL. It is fetched again from there when it changes.
    `overwrite_session` replaces values in it, by field name (`api_url`), each time.
    `timeout` and `connector` are the session's HTTP requests', the fetch of the
    session resource among them; see JMAPSession, as for `enable_sse`, `enable_ws`
    and `accept_language`.

    Enter the result, `async with start_session(...) as session:`, or await it.
    """

    async def start() -> S:
        values, session_url = await _load_session_resource(
            auth_provider,
            jmap_session_endpoint,
            nameserver,
            allow_insecure_srv_lookup=allow_insecure_srv_lookup,
            client_timeout=timeout,
            connector=connector,
        )
        return session_cls(
            auth_provider,
            values,
            *capabilities,  # pyright: ignore[reportArgumentType]
            reuse_client=reuse_client,
            timeout=timeout,
            connector=connector,
            session_url=session_url,
            overwrite_session=overwrite_session,
            enable_sse=enable_sse,
            enable_ws=enable_ws,
            accept_language=accept_language,
        )

    return SessionStart(start())
