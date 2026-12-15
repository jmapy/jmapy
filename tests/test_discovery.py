# Copyright (c) 2026 Nathan Zilora
# SPDX-License-Identifier: MIT

import asyncio
from typing import cast, override

import dns.asyncquery
import pytest
from aiohttp import (
    BaseConnector,
    ClientConnectionError,
    ClientHandlerType,
    ClientRequest,
    ClientResponse,
    ClientTimeout,
)
from aiohttp.client import DEFAULT_TIMEOUT

import jmapy.session
from jmapy.auth import AccountAuthProtocol, BasicLogin
from jmapy.capability.core import CoreCapability
from jmapy.errors import JMAPYSessionError
from jmapy.session import JMAPSession, start_session
from tests.fakes import (
    EMAIL,
    PASSWORD,
    FakeDNS,
    FakeHTTP,
    NotesCapability,
    session_resource,
)

LOGIN = BasicLogin(EMAIL, PASSWORD)


def serving(*hosts: str, status: int = 200) -> FakeHTTP:
    """Answer the session resource at each of `hosts` ("host:port"), naming the host."""
    return FakeHTTP(
        {
            f"https://{host}/.well-known/jmap": (
                status,
                session_resource(f"https://{host}"),
            )
            for host in hosts
        }
    )


def discover(
    monkeypatch: pytest.MonkeyPatch,
    resolver: FakeDNS,
    http: FakeHTTP,
    auth: AccountAuthProtocol = LOGIN,
    *,
    allow_insecure: bool = False,
) -> JMAPSession:
    monkeypatch.setattr(dns.asyncquery, "udp", resolver.udp)
    monkeypatch.setattr(dns.asyncquery, "tcp", resolver.tcp)
    monkeypatch.setattr(jmapy.session, "ClientSession", http)
    return asyncio.run(
        start_session(auth, NotesCapability, allow_insecure_srv_lookup=allow_insecure)
    )


def test_the_srv_record_of_the_login_domain_locates_the_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolver = FakeDNS(["10 5 8443 jmap.example.com."])
    http = serving("jmap.example.com:8443")

    session = discover(monkeypatch, resolver, http)

    assert resolver.queries == [("udp", "_jmap._tcp.example.com.", "1.1.1.1")]
    assert http.requested == ["https://jmap.example.com:8443/.well-known/jmap"]
    assert http.middlewares == (LOGIN.middleware,)
    assert session.api_url == "https://jmap.example.com:8443/api/"


def test_servers_are_asked_in_priority_then_weight_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolver = FakeDNS(
        [
            "20 0 443 backup.example.com.",
            "10 5 443 light.example.com.",
            "10 50 443 heavy.example.com.",
        ]
    )
    http = serving("backup.example.com:443")

    session = discover(monkeypatch, resolver, http)

    assert http.requested == [
        "https://heavy.example.com:443/.well-known/jmap",
        "https://light.example.com:443/.well-known/jmap",
        "https://backup.example.com:443/.well-known/jmap",
    ]
    assert session.api_url == "https://backup.example.com:443/api/"
    # Where it comes from again when it changes.
    assert session.session_url == "https://backup.example.com:443/.well-known/jmap"


def test_the_first_server_to_answer_is_the_one_used(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolver = FakeDNS(["10 0 443 jmap.example.com.", "20 0 443 spare.example.com."])
    http = serving("jmap.example.com:443", "spare.example.com:443")

    session = discover(monkeypatch, resolver, http)

    assert http.requested == ["https://jmap.example.com:443/.well-known/jmap"]
    assert session.api_url == "https://jmap.example.com:443/api/"


def test_servers_that_fail_are_skipped(monkeypatch: pytest.MonkeyPatch) -> None:
    resolver = FakeDNS(["10 0 443 down.example.com.", "20 0 443 up.example.com."])
    http = serving("up.example.com:443")

    session = discover(monkeypatch, resolver, http)

    assert http.requested == [
        "https://down.example.com:443/.well-known/jmap",
        "https://up.example.com:443/.well-known/jmap",
    ]
    assert session.api_url == "https://up.example.com:443/api/"


def test_a_target_with_several_addresses_is_asked_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolver = FakeDNS(
        ["10 0 443 jmap.example.com.", "20 0 443 spare.example.com."],
        {"jmap.example.com.": ["192.0.2.10", "192.0.2.11"]},
    )
    http = serving("spare.example.com:443")

    _ = discover(monkeypatch, resolver, http)

    assert http.requested == [
        "https://jmap.example.com:443/.well-known/jmap",
        "https://spare.example.com:443/.well-known/jmap",
    ]


def test_a_truncated_answer_is_asked_again_over_tcp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolver = FakeDNS(["10 0 443 jmap.example.com."], truncated=True)

    _ = discover(monkeypatch, resolver, serving("jmap.example.com:443"))

    assert [transport for transport, _, _ in resolver.queries] == ["udp", "tcp"]


def test_unsigned_srv_records_are_ignored_unless_allowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolver = FakeDNS(["10 0 443 jmap.example.com."], authenticated=False)
    http = serving("jmap.example.com:443", "example.com")

    session = discover(monkeypatch, resolver, http)

    assert http.requested == ["https://example.com/.well-known/jmap"]
    assert session.api_url == "https://example.com/api/"


def test_unsigned_srv_records_are_used_when_allowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolver = FakeDNS(["10 0 443 jmap.example.com."], authenticated=False)
    http = serving("jmap.example.com:443", "example.com")

    _ = discover(monkeypatch, resolver, http, allow_insecure=True)

    assert http.requested == ["https://jmap.example.com:443/.well-known/jmap"]


def test_a_domain_without_srv_records_is_asked_at_its_well_known_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    http = serving("example.com")

    session = discover(monkeypatch, FakeDNS(), http)

    assert http.requested == ["https://example.com/.well-known/jmap"]
    assert session.api_url == "https://example.com/api/"


def test_no_server_answering_fails_the_session(monkeypatch: pytest.MonkeyPatch) -> None:
    http = serving("jmap.example.com:443", status=503)

    with pytest.raises(ValueError, match="No JMAP Session APIs returned") as error:
        _ = discover(monkeypatch, FakeDNS(["10 0 443 jmap.example.com."]), http)

    assert isinstance(error.value, JMAPYSessionError)
    assert error.value.attempts == [
        ("https://jmap.example.com:443/.well-known/jmap", 503)
    ]
    assert not error.value.login_refused


def test_servers_that_cannot_be_reached_are_skipped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolver = FakeDNS(["10 0 443 down.example.com.", "20 0 443 up.example.com."])
    http = serving("up.example.com:443")
    http.errors["https://down.example.com:443/.well-known/jmap"] = (
        ClientConnectionError("refused")
    )

    session = discover(monkeypatch, resolver, http)

    assert session.api_url == "https://up.example.com:443/api/"


def test_every_failure_is_kept_when_no_server_answers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolver = FakeDNS(["10 0 443 down.example.com.", "20 0 443 up.example.com."])
    http = serving("up.example.com:443", status=401)
    refused = ClientConnectionError("refused")
    http.errors["https://down.example.com:443/.well-known/jmap"] = refused

    with pytest.raises(JMAPYSessionError) as error:
        _ = discover(monkeypatch, resolver, http)

    assert error.value.attempts == [
        ("https://down.example.com:443/.well-known/jmap", refused),
        ("https://up.example.com:443/.well-known/jmap", 401),
    ]
    assert error.value.login_refused
    assert "https://up.example.com:443/.well-known/jmap gave 401" in str(error.value)


def test_relative_urls_are_resolved_against_the_session_resource(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    endpoint = "https://jmap.example.com:8443/.well-known/jmap"
    monkeypatch.setattr(
        jmapy.session,
        "ClientSession",
        FakeHTTP({endpoint: (200, session_resource(""))}),
    )

    session = asyncio.run(
        start_session(LOGIN, NotesCapability, jmap_session_endpoint=endpoint)
    )

    assert session.api_url == "https://jmap.example.com:8443/api/"
    assert session.upload_url == "https://jmap.example.com:8443/upload/{accountId}/"
    assert session.download_url.startswith("https://jmap.example.com:8443/download/")
    assert session.sse_url.startswith("https://jmap.example.com:8443/events/?types=")


def test_the_session_resource_can_be_overwritten(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    endpoint = "https://jmap.example.com/.well-known/jmap"
    monkeypatch.setattr(
        jmapy.session,
        "ClientSession",
        FakeHTTP({endpoint: (200, session_resource("https://jmap.example.com"))}),
    )

    session = asyncio.run(
        start_session(
            LOGIN,
            NotesCapability,
            jmap_session_endpoint=endpoint,
            overwrite_session={"api_url": "http://10.0.0.5:8080/api/"},
        )
    )

    assert session.api_url == "http://10.0.0.5:8080/api/"
    assert session.upload_url == "https://jmap.example.com/upload/{accountId}/"


def test_http_clients_get_the_timeout_and_connector(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    endpoint = "https://jmap.example.com/.well-known/jmap"
    http = FakeHTTP({endpoint: (200, session_resource("https://jmap.example.com"))})
    monkeypatch.setattr(jmapy.session, "ClientSession", http)
    timeout = ClientTimeout(sock_connect=5, sock_read=30)
    connector = cast("BaseConnector", object())

    plain = asyncio.run(start_session(LOGIN, jmap_session_endpoint=endpoint))
    defaults = http.options
    shared = asyncio.run(
        start_session(
            LOGIN, jmap_session_endpoint=endpoint, timeout=timeout, connector=connector
        )
    )
    discovery = http.options
    _ = shared.client

    assert (plain.timeout, plain.connector) == (None, None)
    assert defaults == {
        "timeout": DEFAULT_TIMEOUT,
        "connector": None,
        "connector_owner": True,
    }
    assert (shared.timeout, shared.connector) == (timeout, connector)
    expected = {"timeout": timeout, "connector": connector, "connector_owner": False}
    assert discovery == expected
    assert http.options == expected


class TokenAuth(AccountAuthProtocol):
    """A login that doesn't name a domain."""

    @override
    async def middleware(
        self, request: ClientRequest, handler: ClientHandlerType
    ) -> ClientResponse:
        return await handler(request)

    @property
    @override
    def domain(self) -> None:
        return None


def test_a_login_without_a_domain_has_no_server_to_ask(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolver = FakeDNS()
    http = serving("None")

    with pytest.raises(
        ValueError, match="give start_session its jmap_session_endpoint"
    ):
        _ = discover(monkeypatch, resolver, http, TokenAuth())

    assert resolver.queries == []
    assert http.requested == []


def test_the_nameserver_and_session_class_can_be_chosen(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class MySession(JMAPSession): ...

    resolver = FakeDNS(["10 0 443 jmap.example.com."])
    monkeypatch.setattr(dns.asyncquery, "udp", resolver.udp)
    monkeypatch.setattr(jmapy.session, "ClientSession", serving("jmap.example.com:443"))

    session = asyncio.run(
        start_session(
            LOGIN,
            CoreCapability,
            NotesCapability,
            nameserver="192.0.2.53",
            session_cls=MySession,
        )
    )

    assert resolver.queries == [("udp", "_jmap._tcp.example.com.", "192.0.2.53")]
    assert isinstance(session, MySession)
    assert type(session.core) is CoreCapability
