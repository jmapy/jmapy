# Copyright (c) 2026 Nathan Zilora
# SPDX-License-Identifier: MIT

"""
Logins with OAuth access tokens, for OAuth 2.0 (RFC 6749) and OAuth 2.1 servers.

An OAuthClient asks an authorization server for tokens, by the grants both versions
have: client credentials, an authorization code with PKCE (RFC 7636), a device code
(RFC 8628) and a refresh token; and by a password, which only OAuth 2.0 has. Each
gives an OAuthLogin for start_session, which sends the access token with every
request (RFC 6750) and renews it as it runs out. A client the server doesn't know
yet can register itself with it first (RFC 7591).
"""

import asyncio
import base64
import hashlib
import inspect
import secrets
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Self, TypedDict, Unpack, override
from urllib.parse import parse_qsl, quote_plus, urlencode, urlsplit

from aiohttp import (
    BaseConnector,
    ClientHandlerType,
    ClientRequest,
    ClientResponse,
    ClientSession,
    ClientTimeout,
    encode_basic_auth,
)
from aiohttp.client import DEFAULT_TIMEOUT
from aiohttp.payload import Payload
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError

from jmapy.auth import AccountAuthProtocol
from jmapy.errors import (
    JMAPYError,
    JMAPYOAuthError,
    JMAPYRequestError,
    JMAPYResponseError,
)

DEVICE_CODE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
SLOW_DOWN = 5.0
"""The seconds a device code login waits longer between its polls, when told to."""

type TokenListener = Callable[[OAuthToken], object]
"""What an OAuthLogin calls with each new token: a function, or a coroutine one."""


class OAuthServer(BaseModel):
    """
    An authorization server: where its endpoints are.

    Name them, or have `discover` read them from the metadata the server publishes.
    """

    model_config = ConfigDict(frozen=True)  # pyright: ignore[reportUnannotatedClassAttribute]

    token_endpoint: str
    authorization_endpoint: str | None = None
    """Where a user logs in: an authorization code login needs it."""
    device_authorization_endpoint: str | None = None
    """Where a device code login begins."""
    registration_endpoint: str | None = None
    """Where a client registers itself, as OAuthClient.register does."""
    issuer: str | None = None
    """The server's own name for itself, which its redirects may be checked by."""

    @classmethod
    async def discover(
        cls,
        issuer: str,
        *,
        timeout: ClientTimeout | None = None,  # noqa: ASYNC109  # aiohttp's, as start_session's
        connector: BaseConnector | None = None,
    ) -> Self | None:
        """
        Return the server that `issuer`, its URL, names, from its metadata.

        The metadata is looked for where RFC 8414 puts it, and then where OpenID
        Connect Discovery does. None if it is at neither. JMAPYResponseError if what
        is there is the metadata of another issuer, which mustn't be used.
        """
        parts = urlsplit(issuer)
        path = parts.path.rstrip("/")
        places = (
            f"/.well-known/oauth-authorization-server{path}",
            f"{path}/.well-known/openid-configuration",
        )
        async with _http_client(timeout, connector) as client:
            for place in places:
                url = parts._replace(path=place).geturl()
                async with client.get(url) as response:
                    if response.status != 200:
                        continue
                    metadata = await response.read()
                try:
                    server = cls.model_validate_json(metadata)
                except ValidationError:
                    # Something else is there, as the page a web app has everywhere.
                    continue
                # A trailing slash aside, the two must be the same (section 3.3).
                if (server.issuer or "").rstrip("/") != issuer.rstrip("/"):
                    msg = f"{url} is the metadata of {server.issuer}, not of {issuer}"
                    raise JMAPYResponseError(msg)
                return server
        return None


class OAuthToken(BaseModel):
    """
    What a token endpoint granted: an access token, and what came with it.

    To keep one between runs, store its `model_dump_json()`, and read that back
    with `OAuthToken.model_validate_json`.
    """

    model_config = ConfigDict(frozen=True)  # pyright: ignore[reportUnannotatedClassAttribute]

    access_token: str = Field(repr=False)
    refresh_token: str | None = Field(default=None, repr=False)
    """What gets the next access token, if the server gave one."""
    expires_at: AwareDatetime | None = None
    """When the access token stops working, if the server said how long it lasts."""
    scope: str | None = None

    def expires_within(self, seconds: float) -> bool:
        """Whether the access token stops working within `seconds` from now."""
        if self.expires_at is None:
            return False
        return self.expires_at - datetime.now(UTC) <= timedelta(seconds=seconds)


class LoginOptions(TypedDict, total=False):
    """What each way to log in passes on to the OAuthLogin it gives."""

    on_token: TokenListener | None
    domain: str | None
    leeway: float


class ClientMetadata(TypedDict, total=False):
    """
    What a client asks to be registered as, by the names RFC 7591 gives (section 2).

    A server fills in what is left out, and may change what is asked for.
    """

    client_name: str
    redirect_uris: list[str]
    """Where the server may send a user's browser back to: each one whole."""
    token_endpoint_auth_method: str
    """
    How the client proves who it is: "none" for a public client, which gets no
    secret, or "client_secret_basic", which a server takes it to be when left out,
    or "client_secret_post".
    """
    grant_types: list[str]
    """The grants it will ask by; a server takes it to be authorization_code only."""
    response_types: list[str]
    """["code"] with the authorization code grant, which is also what is assumed."""
    scope: str
    """The scopes it may ask for, with spaces between."""
    client_uri: str
    logo_uri: str
    tos_uri: str
    policy_uri: str
    contacts: list[str]
    software_id: str
    software_version: str


@dataclass(frozen=True)
class OAuthClient:
    """
    A client registered with an authorization server, which asks it for tokens.

    A confidential client has a `client_secret`, a public one has none. The secret
    goes to the server as HTTP Basic credentials; with `secret_in_body` it goes in
    the request's body instead, for a server that only reads it there. `timeout`
    and `connector` are those of the requests to the server, as start_session's are
    those of the requests to the JMAP server.
    """

    server: OAuthServer
    client_id: str
    client_secret: str | None = field(default=None, repr=False)
    secret_in_body: bool = field(default=False, kw_only=True)
    timeout: ClientTimeout | None = field(default=None, kw_only=True)
    connector: BaseConnector | None = field(default=None, kw_only=True)

    @classmethod
    async def register(
        cls,
        server: OAuthServer,
        metadata: ClientMetadata,
        *,
        initial_access_token: str | None = None,
        timeout: ClientTimeout | None = None,  # noqa: ASYNC109  # aiohttp's, as start_session's
        connector: BaseConnector | None = None,
    ) -> Self:
        """
        Register a new client with `server`, and return it (RFC 7591).

        `metadata` is what it asks to be registered as. A server that doesn't let
        anyone register wants an `initial_access_token`, which it gave out for
        this. `timeout` and `connector` are the client's too.

        Each call registers another client. Keep the `client_id` of the one this
        returns, and its `client_secret` if it has one, and make it again from them
        with OAuthClient the next time.

        ValueError if the server has no registration endpoint; JMAPYOAuthError if
        it refuses the registration, as for a redirect URI it won't have.
        """
        url = server.registration_endpoint
        if url is None:
            msg = "The authorization server has no registration endpoint"
            raise ValueError(msg)

        headers = {"Accept": "application/json"}
        if initial_access_token is not None:
            headers["Authorization"] = f"Bearer {initial_access_token}"
        async with (
            _http_client(timeout, connector) as client,
            # A redirect would have the token sent on to wherever it names.
            client.post(
                url, json=metadata, headers=headers, allow_redirects=False
            ) as response,
        ):
            if not response.ok:
                raise _refusal(url, response.status, await response.read())
            answer = await response.read()
        try:
            registered = _RegistrationResponse.model_validate_json(answer)
        except ValidationError as exc:
            msg = f"{url} did not answer with a registered client"
            raise JMAPYResponseError(msg) from exc
        # The server says how it will have the secret, if not as it was asked to.
        method = registered.token_endpoint_auth_method or metadata.get(
            "token_endpoint_auth_method"
        )
        return cls(
            server,
            registered.client_id,
            registered.client_secret,
            secret_in_body=method == "client_secret_post",
            timeout=timeout,
            connector=connector,
        )

    async def client_credentials(
        self, scope: str | None = None, **options: Unpack[LoginOptions]
    ) -> "OAuthLogin":
        """
        Log in as the client itself, by the client credentials grant.

        The login asks in the same way again whenever its token runs out.
        """
        grant = {"grant_type": "client_credentials", **_scope(scope)}
        return await _login(self, grant, options, again=True)

    async def password(
        self,
        username: str,
        password: str,
        scope: str | None = None,
        **options: Unpack[LoginOptions],
    ) -> "OAuthLogin":
        """
        Log in as a user with their password, by the password grant of OAuth 2.0.

        OAuth 2.1 has no such grant, so a server that keeps to it refuses this. The
        login keeps the password, to ask again when its refresh token runs out.
        """
        grant = {
            "grant_type": "password",
            "username": username,
            "password": password,
            **_scope(scope),
        }
        return await _login(self, grant, options, again=True)

    def authorization_code(
        self,
        redirect_uri: str,
        scope: str | None = None,
        *,
        state: str | None = None,
        code_verifier: str | None = None,
    ) -> "AuthorizationCodeFlow":
        """
        Begin a login as a user, by the authorization code grant with PKCE.

        Send the user's browser to the `url` of the flow this returns. The server
        sends it back to `redirect_uri`: give the URL it came back to, to the
        flow's `login`. To finish somewhere that hasn't the flow, keep its `state`
        and `code_verifier`, and pass them here to make it again.
        """
        endpoint = self.server.authorization_endpoint
        if endpoint is None:
            msg = "The authorization server has no authorization endpoint"
            raise ValueError(msg)
        state = secrets.token_urlsafe(32) if state is None else state
        verifier = secrets.token_urlsafe(64) if code_verifier is None else code_verifier
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        query = urlencode(
            {
                "response_type": "code",
                "client_id": self.client_id,
                "redirect_uri": redirect_uri,
                **_scope(scope),
                "state": state,
                "code_challenge": challenge.rstrip(b"=").decode(),
                "code_challenge_method": "S256",
            }
        )
        parts = urlsplit(endpoint)
        # The endpoint may have a query of its own, which stays (section 3.1).
        query = "&".join(filter(None, (parts.query, query)))
        url = parts._replace(query=query).geturl()
        return AuthorizationCodeFlow(self, redirect_uri, url, state, verifier)

    async def device_code(self, scope: str | None = None) -> "DeviceCodeFlow":
        """
        Begin a login as a user on another device, by the device code grant.

        Show the user the `verification_uri` and `user_code` of the flow this
        returns, and await the flow's `login` while they log in there.
        """
        endpoint = self.server.device_authorization_endpoint
        if endpoint is None:
            msg = "The authorization server has no device authorization endpoint"
            raise ValueError(msg)
        answer = await self._post(endpoint, _scope(scope))
        try:
            device = _DeviceResponse.model_validate_json(answer)
        except ValidationError as exc:
            msg = f"{endpoint} did not answer with a device code"
            raise JMAPYResponseError(msg) from exc
        return DeviceCodeFlow(
            self,
            device.device_code,
            device.user_code,
            device.verification_uri,
            device.verification_uri_complete,
            device.interval,
        )

    async def request_token(self, grant: Mapping[str, str]) -> "OAuthToken":
        """
        Ask the token endpoint for a token by `grant`, the request's parameters.

        JMAPYOAuthError if the server refuses the grant.
        """
        url = self.server.token_endpoint
        answer = await self._post(url, grant)
        try:
            granted = _TokenResponse.model_validate_json(answer)
        except ValidationError as exc:
            msg = f"{url} did not answer with a token"
            raise JMAPYResponseError(msg) from exc
        if granted.token_type.lower() != "bearer":
            msg = f"{url} granted a {granted.token_type} token, not a bearer token"
            raise JMAPYResponseError(msg)
        return OAuthToken(
            access_token=granted.access_token,
            refresh_token=granted.refresh_token,
            expires_at=(
                None
                if granted.expires_in is None
                else datetime.now(UTC) + timedelta(seconds=granted.expires_in)
            ),
            scope=granted.scope,
        )

    async def _post(self, url: str, parameters: Mapping[str, str]) -> bytes:
        """POST `parameters` to `url` as this client, and return what it answers."""
        data = dict(parameters)
        headers = {"Accept": "application/json"}
        if self.client_secret is not None and not self.secret_in_body:
            # Each is form-encoded before it is Basic-encoded (section 2.3.1).
            headers["Authorization"] = encode_basic_auth(
                quote_plus(self.client_id), quote_plus(self.client_secret)
            )
        else:
            data["client_id"] = self.client_id
            if self.client_secret is not None:
                data["client_secret"] = self.client_secret
        async with (
            _http_client(self.timeout, self.connector) as client,
            # A redirect would have the credentials sent on to wherever it names.
            client.post(
                url, data=data, headers=headers, allow_redirects=False
            ) as response,
        ):
            status = response.status
            answer = await response.read()
        if status != 200:
            raise _refusal(url, status, answer)
        return answer


class OAuthLogin(AccountAuthProtocol):
    """
    A login with an OAuth access token, which is renewed as it runs out.

    Every request carries the access token as a bearer token. One that expires
    within `leeway` seconds is renewed before the request goes out. One the server
    refuses, with HTTP 401, is renewed too, and the request sent once more, unless
    its body was a stream, which can't be sent twice.

    A token is renewed with its refresh token. Without one, or when that is refused
    as well, it is renewed by `grant`: the parameters of a token request that can be
    made again, as those of the client credentials grant can. When there is neither,
    the token is sent as it is, and the server's refusal is the request's.

    `on_token` is called with each new token. Save the token there if the login is
    to outlast the program: a server may replace the refresh token every time it is
    used, as OAuth 2.1 has it do for a public client. `domain` is the domain to
    find the JMAP server by, for a session that is given no endpoint.
    """

    def __init__(
        self,
        client: OAuthClient,
        token: OAuthToken,
        *,
        grant: Mapping[str, str] | None = None,
        on_token: TokenListener | None = None,
        domain: str | None = None,
        leeway: float = 30.0,
    ) -> None:
        self.client: OAuthClient = client
        self.leeway: float = leeway
        self._token: OAuthToken = token
        self._grant: Mapping[str, str] | None = grant
        self._on_token: TokenListener | None = on_token
        self._domain: str | None = domain
        self._lock: asyncio.Lock = asyncio.Lock()

    @property
    def token(self) -> OAuthToken:
        """The token in use now."""
        return self._token

    @property
    @override
    def domain(self) -> str | None:
        return self._domain

    @override
    async def middleware(
        self,
        request: ClientRequest,
        handler: ClientHandlerType,
    ) -> ClientResponse:
        token = self._token
        if token.expires_within(self.leeway) and self._renewable(token):
            token = await self._renewed(token)
        request.headers["Authorization"] = f"Bearer {token.access_token}"
        response = await handler(request)
        if response.status != 401 or not self._renewable(token) or _spent(request):
            return response
        _ = response.release()  # pyright: ignore[reportAny]
        token = await self._renewed(token)
        request.headers["Authorization"] = f"Bearer {token.access_token}"
        return await handler(request)

    def _renewable(self, token: OAuthToken) -> bool:
        """Whether there is a way to get the token after `token`."""
        return token.refresh_token is not None or self._grant is not None

    async def _renewed(self, used: OAuthToken) -> OAuthToken:
        """Return the token after `used`, asking for it unless another request did."""
        async with self._lock:
            if self._token is used:
                self._token = await self._replacement(used)
                await _tell(self._on_token, self._token)
            return self._token

    async def _replacement(self, used: OAuthToken) -> OAuthToken:
        """Ask for the token after `used`, by its refresh token or else the grant."""
        if used.refresh_token is not None:
            refresh = {
                "grant_type": "refresh_token",
                "refresh_token": used.refresh_token,
            }
            try:
                token = await self.client.request_token(refresh)
            except JMAPYOAuthError as error:
                # invalid_grant: the refresh token works no more, so only the
                # grant can log in again.
                if error.error != "invalid_grant" or self._grant is None:
                    raise
            else:
                # What the answer leaves out stays as it was (sections 5.1 and 6).
                return token.model_copy(
                    update={
                        "refresh_token": token.refresh_token or used.refresh_token,
                        "scope": token.scope or used.scope,
                    }
                )
        assert self._grant is not None  # _renewable: a refresh token, or the grant
        return await self.client.request_token(self._grant)


@dataclass(frozen=True)
class AuthorizationCodeFlow:
    """
    A login by the authorization code grant that has begun.

    OAuthClient.authorization_code makes one. It always uses PKCE with S256, which
    OAuth 2.1 requires, and OAuth 2.0 servers take or ignore.
    """

    client: OAuthClient
    redirect_uri: str
    url: str
    """Where to send the user's browser, for them to log in and allow the client."""
    state: str
    """What ties the server's redirect to this flow."""
    code_verifier: str = field(repr=False)
    """The secret that proves the code is redeemed by who asked for it."""

    async def login(self, redirect: str, **options: Unpack[LoginOptions]) -> OAuthLogin:
        """
        Finish with `redirect`, the URL the server sent the browser back to.

        JMAPYOAuthError if it says the login was refused, as by a user who said
        no. ValueError if it doesn't answer this flow: its state is another, it
        has no code, or it comes from another issuer than the server (RFC 9207).
        """
        answer = dict(parse_qsl(urlsplit(redirect).query))
        if answer.get("state") != self.state:
            msg = "The redirect is not an answer to this login: its state differs"
            raise ValueError(msg)
        if "error" in answer:
            raise JMAPYOAuthError(
                answer["error"],
                answer.get("error_description"),
                answer.get("error_uri"),
            )
        issuer = self.client.server.issuer
        if issuer is not None and answer.get("iss", issuer) != issuer:
            msg = f"The redirect comes from {answer['iss']}, not from {issuer}"
            raise ValueError(msg)
        if "code" not in answer:
            msg = "The redirect has no authorization code"
            raise ValueError(msg)
        grant = {
            "grant_type": "authorization_code",
            "code": answer["code"],
            # OAuth 2.0 wants it repeated; a 2.1 server must take it as well.
            "redirect_uri": self.redirect_uri,
            "code_verifier": self.code_verifier,
        }
        return await _login(self.client, grant, options, again=False)


@dataclass(frozen=True)
class DeviceCodeFlow:
    """
    A login by the device code grant that has begun (RFC 8628).

    OAuthClient.device_code makes one. The user opens `verification_uri` on any
    device and enters `user_code` there; `verification_uri_complete`, if the
    server gave one, has the code in it already, for a link or a QR code.
    """

    client: OAuthClient
    device_code: str = field(repr=False)
    user_code: str
    verification_uri: str
    verification_uri_complete: str | None
    interval: float
    """The seconds to wait between asking the server whether the user is done."""

    async def login(self, **options: Unpack[LoginOptions]) -> OAuthLogin:
        """
        Wait until the user has logged in, and return the login.

        JMAPYOAuthError if they refuse (access_denied), or take longer than the
        server gives them (expired_token).
        """
        grant = {"grant_type": DEVICE_CODE_GRANT, "device_code": self.device_code}
        interval = self.interval
        while True:
            await asyncio.sleep(interval)
            try:
                return await _login(self.client, grant, options, again=False)
            except JMAPYOAuthError as error:
                if error.error == "slow_down":
                    interval += SLOW_DOWN
                elif error.error != "authorization_pending":
                    raise


class _TokenResponse(BaseModel):
    """A token endpoint's answer to a grant it accepts (RFC 6749, section 5.1)."""

    access_token: str
    token_type: str
    expires_in: float | None = None
    refresh_token: str | None = None
    scope: str | None = None


class _ErrorResponse(BaseModel):
    """An authorization server's answer to what it refuses (section 5.2)."""

    error: str
    error_description: str | None = None
    error_uri: str | None = None


class _RegistrationResponse(BaseModel):
    """A registration endpoint's answer to a client it registers (RFC 7591, 3.2.1)."""

    client_id: str
    client_secret: str | None = None
    token_endpoint_auth_method: str | None = None


class _DeviceResponse(BaseModel):
    """A device authorization endpoint's answer (RFC 8628, section 3.2)."""

    device_code: str
    user_code: str
    verification_uri: str
    verification_uri_complete: str | None = None
    interval: float = 5.0


def _http_client(
    timeout: ClientTimeout | None, connector: BaseConnector | None
) -> ClientSession:
    """Return a new HTTP client, with no login: one given a connector shares it."""
    return ClientSession(
        timeout=DEFAULT_TIMEOUT if timeout is None else timeout,
        connector=connector,
        connector_owner=connector is None,
    )


def _refusal(url: str, status: int, answer: bytes) -> JMAPYError:
    """Return what the error that `url` answered with, of `status`, raises."""
    try:
        refusal = _ErrorResponse.model_validate_json(answer)
    except ValidationError:
        return JMAPYRequestError(url, status)
    return JMAPYOAuthError(refusal.error, refusal.error_description, refusal.error_uri)


def _scope(scope: str | None) -> dict[str, str]:
    """Return the parameter that asks for `scope`, or none to leave it to the server."""
    return {} if scope is None else {"scope": scope}


def _spent(request: ClientRequest) -> bool:
    """Whether `request` had a body that can't be sent a second time."""
    return isinstance(request.body, Payload) and request.body.consumed


async def _tell(listener: TokenListener | None, token: OAuthToken) -> None:
    """Call `listener`, if there is one, with `token`, a new one."""
    if listener is not None:
        told = listener(token)
        if inspect.isawaitable(told):
            await told


async def _login(
    client: OAuthClient,
    grant: Mapping[str, str],
    options: LoginOptions,
    *,
    again: bool,
) -> OAuthLogin:
    """
    Return a login with the token that `grant` gets `client`.

    `again` says that the grant can be asked by once more, to renew the token.
    """
    token = await client.request_token(grant)
    await _tell(options.get("on_token"), token)
    return OAuthLogin(client, token, grant=grant if again else None, **options)
