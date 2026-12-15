# Copyright (c) 2026 Nathan Zilora
# SPDX-License-Identifier: MIT

import asyncio
import json
import logging
import time
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qsl, quote_plus, urlencode, urlsplit

import pytest
from aiohttp import ClientSession, ClientTimeout, TCPConnector, encode_basic_auth

import jmapy.oauth
from jmapy.capability.core import Core
from jmapy.errors import (
    JMAPYAuthenticationError,
    JMAPYOAuthError,
    JMAPYRequestError,
    JMAPYResponseError,
    JMAPYSessionError,
)
from jmapy.oauth import (
    ClientMetadata,
    OAuthClient,
    OAuthLogin,
    OAuthServer,
    OAuthToken,
)
from jmapy.session import JMAPSession, SessionStart, start_session
from tests.fakes import (
    ACCOUNT,
    DEVICE_CODE_GRANT,
    EMAIL,
    OAUTH_CLIENT,
    OAUTH_SECRET,
    PASSWORD,
    TOKEN,
    FakeJMAPServer,
    FakeOAuthServer,
    Note,
    NotesCapability,
    eventually,
    serve,
    serve_oauth,
)

REDIRECT_URI = "https://app.example.com/callback"
ELSEWHERE = OAuthServer(
    token_endpoint="https://login.example.com/token",  # noqa: S106
    authorization_endpoint="https://login.example.com/authorize?tenant=1",
)
"""A server that is never asked: one without an issuer or a device endpoint."""


@dataclass
class Servers:
    jmap: FakeJMAPServer
    oauth: FakeOAuthServer
    endpoint: str
    """The URL of the JMAP server's session resource."""
    client: OAuthClient

    def session(self, login: OAuthLogin) -> SessionStart[JMAPSession]:
        return start_session(
            login, NotesCapability, jmap_session_endpoint=self.endpoint
        )

    def grants(self) -> list[str]:
        """Return the grant type of each token request, in order."""
        return [request["grant_type"] for request in self.oauth.requests]

    def api_calls(self) -> int:
        """Return how many requests came to the JMAP API, refused ones too."""
        return [path for path, _ in self.jmap.connections].count("/api/")


@asynccontextmanager
async def running() -> AsyncGenerator[Servers]:
    """Run a JMAP server and the authorization server it trusts, with a client."""
    jmap = FakeJMAPServer()
    oauth = FakeOAuthServer(jmap)
    async with serve(jmap) as endpoint, serve_oauth(oauth) as issuer:
        server = await OAuthServer.discover(issuer)
        assert server is not None
        yield Servers(
            jmap, oauth, endpoint, OAuthClient(server, OAUTH_CLIENT, OAUTH_SECRET)
        )


async def echo(session: JMAPSession) -> None:
    _ = await session.execute(Core.echo({"n": 1}))


def test_a_server_is_found_by_the_metadata_at_its_well_known_url() -> None:
    async def scenario() -> None:
        oauth = FakeOAuthServer(FakeJMAPServer())
        async with serve_oauth(oauth) as issuer:
            server = await OAuthServer.discover(issuer + "/")

        assert server == OAuthServer(
            issuer=issuer,
            token_endpoint=f"{issuer}/token",
            authorization_endpoint=f"{issuer}/authorize",
            device_authorization_endpoint=f"{issuer}/device",
            registration_endpoint=f"{issuer}/register",
        )

    asyncio.run(scenario())


@pytest.mark.parametrize("oidc", [False, True])
def test_an_issuer_with_a_path_is_found_where_each_standard_puts_it(
    *, oidc: bool
) -> None:
    async def scenario() -> None:
        oauth = FakeOAuthServer(FakeJMAPServer())
        oauth.path = "/tenants/1"
        oauth.oidc = oidc
        async with serve_oauth(oauth) as issuer:
            server = await OAuthServer.discover(issuer)

        assert issuer.endswith("/tenants/1")
        assert server is not None
        assert server.issuer == issuer
        assert server.token_endpoint == f"{oauth.base}/token"

    asyncio.run(scenario())


def test_metadata_of_another_issuer_is_refused() -> None:
    async def scenario() -> None:
        oauth = FakeOAuthServer(FakeJMAPServer())
        async with serve_oauth(oauth) as issuer:
            oauth.metadata = {**oauth.published(), "issuer": "https://elsewhere.test"}
            with pytest.raises(JMAPYResponseError, match="not of") as error:
                _ = await OAuthServer.discover(issuer)

        assert "https://elsewhere.test" in str(error.value)

    asyncio.run(scenario())


def test_what_is_not_metadata_is_passed_over() -> None:
    async def scenario() -> None:
        oauth = FakeOAuthServer(FakeJMAPServer())
        async with serve_oauth(oauth) as issuer:
            oauth.metadata = {"issuer": issuer}
            assert await OAuthServer.discover(issuer) is None

    asyncio.run(scenario())


def test_a_server_that_publishes_no_metadata_is_not_found() -> None:
    async def scenario() -> None:
        oauth = FakeOAuthServer(FakeJMAPServer())
        oauth.path = "/tenants/1"
        async with serve_oauth(oauth):
            assert await OAuthServer.discover(oauth.base) is None

    asyncio.run(scenario())


def test_a_public_client_registers_itself_and_logs_in() -> None:
    async def scenario() -> None:
        async with running() as servers:
            server = servers.client.server
            metadata: ClientMetadata = {
                "client_name": "Notes",
                "redirect_uris": [REDIRECT_URI],
                "token_endpoint_auth_method": "none",
                "grant_types": ["authorization_code", "refresh_token"],
                "scope": "notes",
            }
            client = await OAuthClient.register(server, metadata)
            flow = client.authorization_code(REDIRECT_URI, "notes")
            login = await flow.login(servers.oauth.authorize(flow.url))
            async with servers.session(login) as session:
                await echo(session)

            assert client == OAuthClient(server, OAUTH_CLIENT)
            assert servers.oauth.registrations == [(None, metadata)]
            assert servers.oauth.credentials == [None]
            assert servers.oauth.requests[0]["client_id"] == OAUTH_CLIENT

    asyncio.run(scenario())


def test_a_confidential_client_registers_with_an_initial_access_token() -> None:
    async def scenario() -> None:
        async with running() as servers, TCPConnector() as connector:
            server = servers.client.server
            servers.oauth.registration_token = "let-me-in"  # noqa: S105
            with pytest.raises(JMAPYOAuthError) as error:
                _ = await OAuthClient.register(server, {"client_name": "Notes"})
            assert error.value.error == "invalid_token"

            timeout = ClientTimeout(total=5)
            client = await OAuthClient.register(
                server,
                {"client_name": "Notes"},
                initial_access_token="let-me-in",  # noqa: S106
                timeout=timeout,
                connector=connector,
            )
            login = await client.client_credentials()

            # A server takes a client that doesn't say to have a secret, sent as Basic.
            assert client == OAuthClient(
                server, OAUTH_CLIENT, OAUTH_SECRET, timeout=timeout, connector=connector
            )
            assert servers.oauth.registrations[1] == (
                "Bearer let-me-in",
                {"client_name": "Notes"},
            )
            assert login.token.access_token in servers.jmap.tokens
            assert not connector.closed

    asyncio.run(scenario())


@pytest.mark.parametrize("echoed", [True, False])
def test_a_client_registered_to_send_its_secret_in_the_body_does(
    *, echoed: bool
) -> None:
    async def scenario() -> None:
        async with running() as servers:
            if not echoed:
                # A server that doesn't say how it registered the client.
                servers.oauth.registered = {
                    "client_id": OAUTH_CLIENT,
                    "client_secret": OAUTH_SECRET,
                }
            client = await OAuthClient.register(
                servers.client.server,
                {"token_endpoint_auth_method": "client_secret_post"},
            )
            _ = await client.client_credentials()

            assert client.secret_in_body
            assert servers.oauth.credentials == [None]
            assert servers.oauth.requests[0]["client_secret"] == OAUTH_SECRET

    asyncio.run(scenario())


def test_a_registration_the_server_refuses_raises_what_it_says() -> None:
    async def scenario() -> None:
        async with running() as servers:
            with pytest.raises(JMAPYOAuthError) as error:
                _ = await OAuthClient.register(
                    servers.client.server, {"redirect_uris": [f"{REDIRECT_URI}#here"]}
                )

            assert error.value.error == "invalid_redirect_uri"

    asyncio.run(scenario())


def test_an_answer_that_is_not_a_registered_client_raises() -> None:
    async def scenario() -> None:
        async with running() as servers:
            servers.oauth.registered = {"client_name": "Notes"}
            with pytest.raises(JMAPYResponseError, match="a registered client"):
                _ = await OAuthClient.register(servers.client.server, {})

    asyncio.run(scenario())


def test_a_client_logs_in_as_itself_and_its_requests_carry_the_token() -> None:
    async def scenario() -> None:
        async with running() as servers:
            login = await servers.client.client_credentials("notes")
            async with servers.session(login) as session:
                await echo(session)

            assert servers.jmap.tokens == {login.token.access_token}
            assert login.token.scope == "notes"
            assert login.token.refresh_token is None
            assert login.domain is None
            assert not login.token.expires_within(3000)
            assert login.token.expires_within(4000)
            assert servers.oauth.requests == [
                {"grant_type": "client_credentials", "scope": "notes"}
            ]
            # The ID and the secret are form-encoded before they are Basic-encoded.
            assert servers.oauth.credentials == [
                encode_basic_auth(quote_plus(OAUTH_CLIENT), quote_plus(OAUTH_SECRET))
            ]

    asyncio.run(scenario())


def test_a_secret_goes_in_the_body_when_asked() -> None:
    async def scenario() -> None:
        async with running() as servers:
            client = replace(servers.client, secret_in_body=True)
            _ = await client.client_credentials()

            assert servers.oauth.credentials == [None]
            assert servers.oauth.requests == [
                {
                    "grant_type": "client_credentials",
                    "client_id": OAUTH_CLIENT,
                    "client_secret": OAUTH_SECRET,
                }
            ]

    asyncio.run(scenario())


def test_a_public_client_sends_only_its_id() -> None:
    async def scenario() -> None:
        async with running() as servers:
            servers.oauth.public = True
            client = OAuthClient(servers.client.server, OAUTH_CLIENT)
            login = await client.password(EMAIL, PASSWORD, domain="example.com")
            async with servers.session(login) as session:
                await echo(session)

            assert login.domain == "example.com"
            assert servers.oauth.credentials == [None]
            assert servers.oauth.requests == [
                {
                    "grant_type": "password",
                    "username": EMAIL,
                    "password": PASSWORD,
                    "client_id": OAUTH_CLIENT,
                }
            ]

    asyncio.run(scenario())


def test_a_wrong_password_is_refused_with_what_the_server_says() -> None:
    async def scenario() -> None:
        async with running() as servers:
            with pytest.raises(JMAPYOAuthError) as error:
                _ = await servers.client.password(EMAIL, "wrong")

        assert error.value.error == "invalid_grant"
        assert error.value.description == "Refused: invalid_grant"
        assert error.value.uri == "https://example.com/errors/invalid_grant"
        assert str(error.value) == (
            "The authorization server refused the request: invalid_grant "
            "(Refused: invalid_grant)"
        )

    asyncio.run(scenario())


def test_a_wrong_client_secret_is_refused() -> None:
    async def scenario() -> None:
        async with running() as servers:
            client = replace(servers.client, client_secret="wrong")  # noqa: S106
            with pytest.raises(JMAPYOAuthError) as error:
                _ = await client.client_credentials()

        assert error.value.error == "invalid_client"

    asyncio.run(scenario())


def test_a_token_about_to_expire_is_renewed_before_the_request() -> None:
    async def scenario() -> None:
        async with running() as servers:
            seen: list[OAuthToken] = []
            servers.oauth.expires_in = 10
            login = await servers.client.password(EMAIL, PASSWORD, on_token=seen.append)
            first = login.token
            servers.oauth.expires_in = 3600
            async with servers.session(login) as session:
                await echo(session)

            assert servers.grants() == ["password", "refresh_token"]
            assert servers.oauth.requests[1]["refresh_token"] == first.refresh_token
            assert seen == [first, login.token]
            # The server replaced the refresh token, and the login has the new one.
            assert {login.token.refresh_token} == servers.oauth.refresh_tokens
            assert servers.api_calls() == 1

    asyncio.run(scenario())


def test_a_client_asks_again_when_its_token_runs_out() -> None:
    async def scenario() -> None:
        async with running() as servers:
            servers.oauth.expires_in = 10
            login = await servers.client.client_credentials(leeway=5)
            async with servers.session(login) as session:
                await echo(session)
                assert servers.grants() == ["client_credentials"]
                login.leeway = 30
                await echo(session)
                await echo(session)

            assert servers.grants() == ["client_credentials"] * 3

    asyncio.run(scenario())


def test_a_token_without_an_expiry_is_renewed_only_when_refused() -> None:
    async def scenario() -> None:
        async with running() as servers:
            servers.oauth.expires_in = None
            login = await servers.client.password(EMAIL, PASSWORD)
            first = login.token
            async with servers.session(login) as session:
                await echo(session)
                assert login.token is first
                servers.oauth.revoke()
                await echo(session)

            assert first.expires_at is None
            assert servers.grants() == ["password", "refresh_token"]
            assert servers.jmap.tokens == {login.token.access_token}
            # The request the server refused, and the same one with the new token.
            assert servers.api_calls() == 3

    asyncio.run(scenario())


def test_a_refused_upload_of_bytes_is_sent_again() -> None:
    async def scenario() -> None:
        async with running() as servers:
            login = await servers.client.client_credentials()
            async with servers.session(login) as session:
                servers.oauth.revoke()
                uploaded = await session.upload(b"hi")

            assert uploaded.blob_id is not None
            assert servers.jmap.blobs[uploaded.blob_id] == b"hi"
            assert servers.grants() == ["client_credentials"] * 2

    asyncio.run(scenario())


def test_a_refused_stream_is_not_sent_again() -> None:
    async def scenario() -> None:
        async def stream() -> AsyncGenerator[bytes]:
            yield b"hi"

        async with running() as servers:
            login = await servers.client.client_credentials()
            servers.oauth.revoke()
            url = servers.endpoint.replace("/.well-known/jmap", f"/upload/{ACCOUNT}/")
            async with (
                ClientSession(middlewares=(login.middleware,)) as http,
                http.post(url, data=stream()) as response,
            ):
                assert response.status == 401

            assert servers.grants() == ["client_credentials"]

    asyncio.run(scenario())


def test_requests_at_once_renew_the_token_once() -> None:
    async def scenario() -> None:
        async with running() as servers:
            login = await servers.client.password(EMAIL, PASSWORD)
            async with servers.session(login) as session:
                servers.oauth.revoke()
                _ = await asyncio.gather(*(echo(session) for _ in range(4)))

            # A second use of the refresh token would have been refused.
            assert servers.grants() == ["password", "refresh_token"]

    asyncio.run(scenario())


def test_a_refresh_that_gives_no_refresh_token_keeps_the_one_used() -> None:
    async def scenario() -> None:
        async with running() as servers:
            servers.oauth.rotates = False
            login = await servers.client.password(EMAIL, PASSWORD, "notes")
            first = login.token
            servers.oauth.revoke()
            async with servers.session(login) as session:
                await echo(session)

            assert login.token.access_token != first.access_token
            assert login.token.refresh_token == first.refresh_token
            assert login.token.scope == "notes"

    asyncio.run(scenario())


def test_a_coroutine_is_awaited_with_each_new_token() -> None:
    async def scenario() -> None:
        seen: list[OAuthToken] = []

        async def save(token: OAuthToken) -> None:
            await asyncio.sleep(0)
            seen.append(token)

        async with running() as servers:
            login = await servers.client.client_credentials(on_token=save)
            first = login.token
            servers.oauth.revoke()
            async with servers.session(login) as session:
                await echo(session)

            assert seen == [first, login.token]
            assert first != login.token

    asyncio.run(scenario())


def test_an_expired_token_with_no_way_to_renew_it_is_sent_as_it_is() -> None:
    async def scenario() -> None:
        async with running() as servers:
            expired = datetime.now(UTC) - timedelta(hours=1)
            token = OAuthToken(access_token=TOKEN, expires_at=expired)
            login = OAuthLogin(servers.client, token)
            async with servers.session(login) as session:
                await echo(session)

            assert token.expires_within(0)
            assert login.token is token
            assert servers.oauth.requests == []

    asyncio.run(scenario())


def test_a_refused_token_with_no_way_to_renew_it_is_a_refused_login() -> None:
    async def scenario() -> None:
        async with running() as servers:
            token = OAuthToken(access_token="unknown")  # noqa: S106
            login = OAuthLogin(servers.client, token)
            with pytest.raises(JMAPYSessionError) as error:
                _ = await servers.session(login)

            assert error.value.login_refused
            assert servers.oauth.requests == []

    asyncio.run(scenario())


def test_a_refresh_token_that_is_refused_ends_a_login_without_a_grant() -> None:
    async def scenario() -> None:
        async with running() as servers:
            token = OAuthToken(
                access_token="old",  # noqa: S106
                refresh_token="gone",  # noqa: S106
            )
            login = OAuthLogin(servers.client, token)
            with pytest.raises(JMAPYOAuthError) as error:
                _ = await servers.session(login)

            assert error.value.error == "invalid_grant"
            assert servers.grants() == ["refresh_token"]
            assert login.token is token

    asyncio.run(scenario())


def test_a_password_login_logs_in_again_when_its_refresh_token_is_refused() -> None:
    async def scenario() -> None:
        async with running() as servers:
            login = await servers.client.password(EMAIL, PASSWORD)
            servers.oauth.revoke()
            servers.oauth.refresh_tokens.clear()
            async with servers.session(login) as session:
                await echo(session)

            assert servers.grants() == ["password", "refresh_token", "password"]
            assert {login.token.refresh_token} == servers.oauth.refresh_tokens

    asyncio.run(scenario())


def test_a_refresh_refused_for_another_reason_is_not_a_reason_to_log_in_again() -> None:
    async def scenario() -> None:
        async with running() as servers:
            login = await servers.client.password(EMAIL, PASSWORD)
            servers.oauth.revoke()
            servers.oauth.failure = (400, json.dumps({"error": "invalid_scope"}))
            with pytest.raises(JMAPYOAuthError) as error:
                _ = await servers.session(login)

            assert error.value.error == "invalid_scope"
            assert error.value.description is None
            assert str(error.value) == (
                "The authorization server refused the request: invalid_scope"
            )
            assert servers.grants() == ["password", "refresh_token"]

    asyncio.run(scenario())


def test_a_request_refused_with_the_new_token_too_is_not_sent_a_third_time() -> None:
    async def scenario() -> None:
        async with running() as servers:
            login = await servers.client.client_credentials()
            async with servers.session(login) as session:
                servers.jmap.failure = (401, "text/plain", "no")
                with pytest.raises(JMAPYAuthenticationError):
                    await echo(session)

            assert servers.grants() == ["client_credentials"] * 2
            assert servers.api_calls() == 2

    asyncio.run(scenario())


def test_the_event_source_logs_in_with_the_token_and_renews_it() -> None:
    async def scenario() -> None:
        async with running() as servers:
            login = await servers.client.password(EMAIL, PASSWORD)
            async with (
                servers.session(login) as session,
                session.state_changes(Note) as changes,
            ):
                session.core.push_retry_delay = 0.01
                await eventually(lambda: len(servers.jmap.event_requests) == 1)
                servers.oauth.revoke()
                servers.jmap.hang_up()
                await eventually(lambda: len(servers.jmap.event_requests) == 2)
                _ = servers.jmap.add_note("Groceries")
                heard = await anext(changes)

            assert heard.changed == {ACCOUNT: {"Note": "1"}}
            assert servers.grants() == ["password", "refresh_token"]

    asyncio.run(scenario())


def test_the_event_source_connects_again_after_a_renewal_that_failed(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def scenario() -> None:
        caplog.set_level(logging.WARNING, "jmapy.capability.core")
        async with running() as servers:
            login = await servers.client.password(EMAIL, PASSWORD)
            async with (
                servers.session(login) as session,
                session.state_changes(Note) as changes,
            ):
                session.core.push_retry_delay = 0.01
                await eventually(lambda: len(servers.jmap.event_requests) == 1)
                servers.oauth.revoke()
                servers.oauth.failure = (503, "<html>Busy</html>")
                servers.jmap.hang_up()
                await eventually(lambda: servers.grants().count("refresh_token") > 1)
                servers.oauth.failure = None
                await eventually(lambda: len(servers.jmap.event_requests) == 2)
                _ = servers.jmap.add_note("Groceries")
                heard = await anext(changes)

            assert heard.changed == {ACCOUNT: {"Note": "1"}}
            assert "/token answered with HTTP 503" in caplog.text

    asyncio.run(scenario())


def test_the_websocket_connects_again_after_a_renewal_that_failed(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def scenario() -> None:
        caplog.set_level(logging.WARNING, "jmapy.capability.core")
        async with running() as servers:
            servers.jmap.websocket = True
            login = await servers.client.password(EMAIL, PASSWORD)
            async with servers.session(login) as session:
                websocket = session.core.websocket
                session.core.push_retry_delay = 0.01
                await eventually(lambda: websocket.connected)
                servers.oauth.revoke()
                servers.oauth.failure = (400, json.dumps({"error": "server_error"}))
                servers.jmap.ws_drop()
                await eventually(lambda: servers.grants().count("refresh_token") > 1)
                assert not websocket.connected
                servers.oauth.failure = None
                await eventually(lambda: websocket.connected)
                await echo(session)

            assert "refused the request: server_error" in caplog.text
            assert len(servers.jmap.ws_requests) == 1

    asyncio.run(scenario())


def test_a_user_logs_in_with_an_authorization_code() -> None:
    async def scenario() -> None:
        async with running() as servers:
            saved: list[str] = []
            flow = servers.client.authorization_code(REDIRECT_URI, "notes")
            redirect = servers.oauth.authorize(flow.url)
            login = await flow.login(
                redirect, on_token=lambda token: saved.append(token.model_dump_json())
            )
            async with servers.session(login) as session:
                await echo(session)

            [asked] = servers.oauth.asked
            assert asked["redirect_uri"] == REDIRECT_URI
            assert asked["scope"] == "notes"
            assert asked["state"] == flow.state
            # The server checked the verifier against the challenge in the URL.
            assert servers.oauth.requests == [
                {
                    "grant_type": "authorization_code",
                    "code": "code-1",
                    "redirect_uri": REDIRECT_URI,
                    "code_verifier": flow.code_verifier,
                }
            ]
            assert login.token.refresh_token is not None
            assert flow.code_verifier not in repr(flow)

            # The saved token logs in when the program runs again.
            [kept] = saved
            again = OAuthLogin(servers.client, OAuthToken.model_validate_json(kept))
            assert again.token == login.token
            servers.oauth.revoke()
            async with servers.session(again) as session:
                await echo(session)
            assert servers.grants() == ["authorization_code", "refresh_token"]

    asyncio.run(scenario())


def test_a_flow_made_again_from_its_state_and_verifier_finishes_the_login() -> None:
    async def scenario() -> None:
        async with running() as servers:
            began = servers.client.authorization_code(REDIRECT_URI)
            answer = dict(parse_qsl(urlsplit(servers.oauth.authorize(began.url)).query))
            flow = servers.client.authorization_code(
                REDIRECT_URI, state=began.state, code_verifier=began.code_verifier
            )
            # A server needn't name itself in its redirect.
            del answer["iss"]
            login = await flow.login(f"{REDIRECT_URI}?{urlencode(answer)}")

            assert flow == began
            assert servers.client.authorization_code(REDIRECT_URI) != began
            assert "scope" not in servers.oauth.asked[0]
            assert login.token.access_token in servers.jmap.tokens

    asyncio.run(scenario())


def test_an_authorization_endpoint_keeps_its_own_query() -> None:
    flow = OAuthClient(ELSEWHERE, "app").authorization_code(REDIRECT_URI)

    assert flow.url.startswith(
        "https://login.example.com/authorize?tenant=1&response_type=code&client_id=app&"
    )
    query = dict(parse_qsl(urlsplit(flow.url).query))
    assert query["redirect_uri"] == REDIRECT_URI
    assert query["code_challenge_method"] == "S256"
    assert len(query["code_challenge"]) == 43


def test_a_login_the_user_refuses_raises_what_the_server_says() -> None:
    async def scenario() -> None:
        async with running() as servers:
            flow = servers.client.authorization_code(REDIRECT_URI)
            redirect = servers.oauth.authorize(flow.url, deny=True)
            with pytest.raises(JMAPYOAuthError) as error:
                _ = await flow.login(redirect)

            assert error.value.error == "access_denied"
            assert error.value.description == "They said no"
            assert error.value.uri is None
            assert servers.oauth.requests == []

    asyncio.run(scenario())


def test_a_redirect_that_does_not_answer_the_flow_is_refused() -> None:
    async def scenario() -> None:
        async with running() as servers:
            flow = servers.client.authorization_code(REDIRECT_URI)
            redirects = {
                "its state differs": {"code": "c", "state": "another"},
                "comes from https://elsewhere.test": {
                    "code": "c",
                    "state": flow.state,
                    "iss": "https://elsewhere.test",
                },
                "has no authorization code": {"state": flow.state},
            }
            for message, answer in redirects.items():
                with pytest.raises(ValueError, match=message):
                    _ = await flow.login(f"{REDIRECT_URI}?{urlencode(answer)}")

            assert servers.oauth.requests == []

    asyncio.run(scenario())


def test_a_redirect_is_not_checked_against_an_issuer_the_server_has_not() -> None:
    async def scenario() -> None:
        async with running() as servers:
            server = servers.client.server.model_copy(update={"issuer": None})
            flow = replace(servers.client, server=server).authorization_code(
                REDIRECT_URI
            )
            login = await flow.login(servers.oauth.authorize(flow.url))

            assert login.token.access_token in servers.jmap.tokens

    asyncio.run(scenario())


def test_a_server_without_the_endpoint_of_a_flow_begins_none() -> None:
    async def scenario() -> None:
        server = OAuthServer(token_endpoint=ELSEWHERE.token_endpoint)
        client = OAuthClient(server, "app")
        with pytest.raises(ValueError, match="no registration endpoint"):
            _ = await OAuthClient.register(server, {"client_name": "app"})
        with pytest.raises(ValueError, match="no authorization endpoint"):
            _ = client.authorization_code(REDIRECT_URI)
        with pytest.raises(ValueError, match="no device authorization endpoint"):
            _ = await client.device_code()

    asyncio.run(scenario())


def test_a_user_logs_in_on_another_device(monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario() -> None:
        monkeypatch.setattr(jmapy.oauth, "SLOW_DOWN", 0.05)
        async with running() as servers:
            servers.oauth.polls = [
                "authorization_pending",
                "slow_down",
                "authorization_pending",
            ]
            flow = await servers.client.device_code("notes")
            began = time.monotonic()
            login = await flow.login()
            waited = time.monotonic() - began
            async with servers.session(login) as session:
                await echo(session)

            activate = f"{servers.oauth.base}/activate"
            assert flow.user_code == "WDJB-MJHT"
            assert flow.verification_uri == activate
            assert flow.verification_uri_complete == f"{activate}?code=WDJB-MJHT"
            assert flow.interval == 0
            assert flow.device_code not in repr(flow)
            assert (
                servers.oauth.requests
                == [{"grant_type": DEVICE_CODE_GRANT, "device_code": flow.device_code}]
                * 4
            )
            # Each of the two polls after slow_down waited that much longer.
            assert waited >= 0.09

    asyncio.run(scenario())


def test_a_device_login_the_user_refuses_raises() -> None:
    async def scenario() -> None:
        async with running() as servers:
            servers.oauth.polls = ["access_denied"]
            flow = await servers.client.device_code()
            with pytest.raises(JMAPYOAuthError) as error:
                _ = await flow.login()

            assert error.value.error == "access_denied"

    asyncio.run(scenario())


def test_what_is_not_a_device_code_is_refused() -> None:
    async def scenario() -> None:
        async with running() as servers:
            servers.oauth.device = {"user_code": "WDJB-MJHT"}
            with pytest.raises(JMAPYResponseError, match="a device code"):
                _ = await servers.client.device_code()

    asyncio.run(scenario())


def test_an_answer_that_is_not_a_token_raises() -> None:
    async def scenario() -> None:
        async with running() as servers:
            servers.oauth.failure = (200, "<html>Welcome</html>")
            with pytest.raises(JMAPYResponseError, match="with a token"):
                _ = await servers.client.client_credentials()

    asyncio.run(scenario())


def test_a_token_that_is_not_a_bearer_token_is_refused() -> None:
    async def scenario() -> None:
        async with running() as servers:
            servers.oauth.token_type = "mac"  # noqa: S105
            with pytest.raises(JMAPYResponseError, match="granted a mac token"):
                _ = await servers.client.client_credentials()

            servers.oauth.token_type = "bearer"  # noqa: S105
            login = await servers.client.client_credentials()
            assert login.token.access_token in servers.jmap.tokens

    asyncio.run(scenario())


def test_an_error_that_is_not_an_oauth_error_raises_with_its_status() -> None:
    async def scenario() -> None:
        async with running() as servers:
            servers.oauth.failure = (503, "<html>Busy</html>")
            with pytest.raises(JMAPYRequestError) as error:
                _ = await servers.client.client_credentials()

            assert type(error.value) is JMAPYRequestError
            assert error.value.status == 503
            assert error.value.url == servers.client.server.token_endpoint

    asyncio.run(scenario())


def test_a_token_is_kept_as_json_and_its_secrets_stay_out_of_reprs() -> None:
    token = OAuthToken(
        access_token="access-1",  # noqa: S106
        refresh_token="refresh-2",  # noqa: S106
        expires_at=datetime(2030, 1, 1, tzinfo=UTC),
        scope="notes",
    )

    assert OAuthToken.model_validate_json(token.model_dump_json()) == token
    assert "access-1" not in repr(token)
    assert "refresh-2" not in repr(token)
    assert OAUTH_SECRET not in repr(OAuthClient(ELSEWHERE, OAUTH_CLIENT, OAUTH_SECRET))
