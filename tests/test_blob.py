# Copyright (c) 2026 Nathan Zilora
# SPDX-License-Identifier: MIT

"""The blob management extension (RFC 9404), against the fake server's."""

import asyncio
import base64
import hashlib
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

import pytest

from jmapy.auth import BasicLogin
from jmapy.capability.blob import (
    BLOB_URN,
    Blob,
    BlobAccountSettings,
    BlobCapability,
    BlobLookupResponse,
    BlobUploadResponse,
    DataSource,
    UploadObject,
)
from jmapy.errors import (
    CapabilityNotSupportedError,
    JMAPYError,
    JMAPYLimitError,
    JMAPYRequestError,
    MethodError,
)
from jmapy.orm.base import DEFAULT, MethodCall, MethodChain, serialize_obj
from jmapy.session import JMAPSession, start_session
from tests.fakes import (
    ACCOUNT,
    BLOB_SETTINGS,
    CORE_URN,
    EMAIL,
    NOTES_URN,
    PASSWORD,
    UNKNOWN_CAPABILITY,
    FakeJMAPServer,
    Note,
    NotesCapability,
    connected,
    serve,
)


def blob_server(**settings: object) -> FakeJMAPServer:
    """Return a server with the blob extension, its settings changed by `settings`."""
    server = FakeJMAPServer()
    server.blob = {**BLOB_SETTINGS, **settings}
    return server


@asynccontextmanager
async def with_blobs(server: FakeJMAPServer) -> AsyncGenerator[JMAPSession]:
    """Start and enter a session with the blob extension and notes on `server`."""
    async with (
        serve(server) as endpoint,
        start_session(
            BasicLogin(EMAIL, PASSWORD),
            NotesCapability,
            BlobCapability,
            jmap_session_endpoint=endpoint,
        ) as session,
    ):
        yield session


def test_data_sources_are_text_bytes_or_ranges_of_blobs() -> None:
    sources = [
        DataSource.from_text("hé"),
        DataSource.from_bytes(b"\xff\x00"),
        DataSource.from_blob("b1"),
        DataSource.from_blob("#k", 2, 3),
        DataSource.from_blob("b1", length=4),
    ]

    assert serialize_obj(sources) == [
        {"data:asText": "hé"},
        {"data:asBase64": "/wA="},
        {"blobId": "b1"},
        {"blobId": "#k", "offset": 2, "length": 3},
        {"blobId": "b1", "length": 4},
    ]


def test_the_extensions_calls_name_it_but_blob_copy_is_cores() -> None:
    [upload] = Blob.upload(
        {"k": UploadObject(data=[DataSource.from_text("hi")], type="text/plain")}
    ).calls
    [get] = Blob.get(["b1"]).calls
    [lookup] = Blob.lookup(["b1"], [Note, "Mailbox"], ACCOUNT).calls
    [copy] = Blob.copy("a2", ACCOUNT, ["b1"]).calls

    assert [upload.capability, get.capability, lookup.capability] == [BLOB_URN] * 3
    assert copy.capability is None
    assert upload.args == {
        "accountId": DEFAULT,
        "create": {"k": {"data": [{"data:asText": "hi"}], "type": "text/plain"}},
    }
    assert upload.resp_cls is BlobUploadResponse
    # The server's default properties: data and size.
    assert get.args == {"accountId": DEFAULT, "ids": ["b1"]}
    assert lookup.args == {
        "accountId": ACCOUNT,
        "typeNames": ["Note", "Mailbox"],
        "ids": ["b1"],
    }
    # Whose capabilities the request must use too.
    assert lookup.refers_to == ("Note", "Mailbox")
    assert lookup.resp_cls is BlobLookupResponse


def test_blob_get_asks_for_properties_digests_and_ranges() -> None:
    [named] = Blob.get(["b1"], [Blob.data_as_text, "size"], digests=["sha-256"]).calls
    [ranged] = Blob.get(["b1"], digests=["sha"], offset=2, length=4).calls

    assert named.args["properties"] == ["data:asText", "size", "digest:sha-256"]
    # Asking for a digest asks for the properties given by default too.
    assert ranged.args == {
        "accountId": DEFAULT,
        "ids": ["b1"],
        "properties": ["data", "size", "digest:sha"],
        "offset": 2,
        "length": 4,
    }


def test_blobs_are_uploaded_read_and_looked_up() -> None:
    async def scenario() -> None:
        server = blob_server()
        async with with_blobs(server) as session:
            made = await session.execute(
                Blob.upload(
                    {
                        "a": UploadObject(
                            data=[DataSource.from_text("hello ")], type="text/plain"
                        ),
                        "b": UploadObject(
                            data=[
                                DataSource.from_blob("#a"),
                                DataSource.from_bytes(b"\xffworld"),
                                DataSource.from_blob("#a", 1, 2),
                            ]
                        ),
                        "past the end": UploadObject(
                            data=[DataSource.from_blob("#a", 4, 10)]
                        ),
                    }
                ).then(Blob.get(["#a", "#b", "gone"], digests=["sha"]))
            )
            _, created = server.set({"create": {"k": {"title": "x", "blobId": "b1"}}})
            looked = await session.execute(Blob.lookup(["b1", "b2", "gone"], [Note]))
            copied = await session.execute(Blob.copy(ACCOUNT, "a2", ["b1"]))

        uploaded, got = made.expect_all()
        assert uploaded.created is not None
        assert {k: (c.id, c.type, c.size) for k, c in uploaded.created.items()} == {
            "a": ("b1", "text/plain", 6),
            "b": ("b2", None, 14),
        }
        assert uploaded.not_created is not None
        assert uploaded.not_created["past the end"].type == "invalidProperties"

        text, binary = got.list
        assert (text.id, text.content(), text.size) == ("b1", b"hello ", 6)
        assert text.is_truncated is None
        sha = hashlib.sha1(b"hello ", usedforsecurity=False).digest()
        assert text.digest("sha") == base64.b64encode(sha).decode()
        assert text.digest("sha-256") is None
        # Not UTF-8, so in base64.
        assert binary.data_as_text is None
        assert binary.content() == b"hello \xffworldel"
        assert got.not_found == ["gone"]

        [note_id] = [c["id"] for c in created["created"].values()]  # pyright: ignore[reportAny]
        found = looked.expect_first()
        assert {info.id: info.matched_ids for info in found.list} == {
            "b1": {"Note": [note_id]},
            "b2": {"Note": []},
        }
        assert found.not_found == ["gone"]
        assert copied.expect_first().copied == {"b1": "b1-copy"}

        # Core's always, the blob extension's for its methods, and for Blob/lookup
        # that of the types it looks in.
        assert [request["using"] for request in server.api_requests] == [
            sorted([BLOB_URN, CORE_URN]),
            sorted([BLOB_URN, CORE_URN, NOTES_URN]),
            [CORE_URN],
        ]

    asyncio.run(scenario())


def test_blob_get_says_when_text_isnt_utf8_or_a_range_goes_past_the_end() -> None:
    async def scenario() -> None:
        server = blob_server()
        server.blobs.update({"b1": b"\xff\xfe", "b2": b"0123456789"})
        async with with_blobs(server) as session:
            response = await session.execute(
                Blob.get(["b1"], [Blob.data_as_text]).then(
                    Blob.get(
                        ["b2"], [Blob.data_as_base64, Blob.size], offset=8, length=4
                    )
                )
            )

        text, ranged = response.expect_all()
        [not_text] = text.list
        assert (not_text.data_as_text, not_text.is_encoding_problem) == (None, True)
        with pytest.raises(TypeError, match="ask for it with the property 'data'"):
            _ = not_text.content()
        [part] = ranged.list
        assert (part.content(), part.size, part.is_truncated) == (b"89", 10, True)

    asyncio.run(scenario())


def test_a_server_without_the_extension_is_not_asked() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        async with with_blobs(server) as session:
            with pytest.raises(CapabilityNotSupportedError) as by_default:
                _ = await session.execute(Blob.get(["b1"]))
            with pytest.raises(CapabilityNotSupportedError) as named:
                _ = await session.execute(Blob.get(["b1"], account_id=ACCOUNT))
            assert not session.supports(BlobCapability)

        assert (by_default.value.capability, by_default.value.account) == (
            BLOB_URN,
            None,
        )
        assert named.value.capability == BLOB_URN
        assert server.api_requests == []

    asyncio.run(scenario())


def test_an_account_without_the_extension_is_not_asked() -> None:
    async def scenario() -> None:
        server = blob_server()
        async with with_blobs(server) as session:
            with pytest.raises(CapabilityNotSupportedError) as refused:
                _ = await session.execute(Blob.get(["b1"], account_id="a2"))

        assert (refused.value.capability, refused.value.account) == (BLOB_URN, "a2")
        assert server.api_requests == []

    asyncio.run(scenario())


def test_the_extension_is_called_only_by_a_session_started_with_it() -> None:
    async def scenario() -> None:
        async with connected(blob_server()) as session:
            with pytest.raises(JMAPYError, match="the session wasn't started with"):
                _ = await session.execute(Blob.get(["b1"]))
        async with with_blobs(blob_server()) as session:
            # Nor can it look in types it hasn't.
            with pytest.raises(JMAPYError, match="has the data type 'Thing'"):
                _ = await session.execute(Blob.lookup(["b1"], ["Thing"]))

    asyncio.run(scenario())


def test_the_session_says_which_capabilities_the_server_has() -> None:
    async def scenario() -> None:
        async with with_blobs(blob_server(maxSizeBlobSet=None)) as session:
            settings = session.setting(BLOB_URN, BlobAccountSettings, ACCOUNT)

            assert session.supports(BlobCapability)
            assert session.supports(NOTES_URN)
            assert not session.supports("urn:example:other")

        assert settings.max_size_blob_set is None
        assert settings.max_data_sources == 64
        assert settings.supported_type_names == ["Note"]
        assert settings.supported_digest_algorithms == ["sha", "sha-256"]

    asyncio.run(scenario())


def test_uploads_over_the_accounts_limits_are_not_sent() -> None:
    async def scenario() -> None:
        server = blob_server(maxDataSources=2, maxSizeBlobSet=10)
        server.blobs["b1"] = b"x" * 20
        async with with_blobs(server) as session:
            with pytest.raises(JMAPYLimitError) as sources:
                _ = await session.execute(
                    Blob.upload(
                        {"k": UploadObject(data=[DataSource.from_text("a")] * 3)}
                    )
                )
            with pytest.raises(JMAPYLimitError) as size:
                _ = await session.execute(
                    Blob.upload(
                        {
                            "k": UploadObject(
                                data=[
                                    DataSource.from_text("é" * 3),
                                    DataSource.from_bytes(b"12345"),
                                ]
                            ),
                            "l": UploadObject(
                                data=[DataSource.from_blob("b1", length=11)]
                            ),
                        }
                    )
                )
            assert server.api_requests == []
            # The size of a blob's range to its end, or of bad base64, isn't known.
            within = await session.execute(
                Blob.upload(
                    {
                        "whole": UploadObject(data=[DataSource.from_blob("b1")]),
                        "bad": UploadObject(data=[DataSource(data_as_base64="!!")]),
                        "fits": UploadObject(data=[DataSource.from_text("0123456789")]),
                    }
                )
            )
            # Nor are the limits of an account given by reference.
            by_reference = await session.execute(
                Note.query().then(
                    lambda found: Blob.upload(
                        {"k": UploadObject(data=[DataSource.from_text("a")] * 3)},
                        account_id=found.account_id,
                    )
                )
            )

        assert (sources.value.limit, sources.value.maximum, sources.value.size) == (
            "maxDataSources",
            2,
            3,
        )
        assert "blob k" in str(sources.value)
        assert (size.value.limit, size.value.maximum, size.value.size) == (
            "maxSizeBlobSet",
            10,
            11,
        )
        made = within.expect_first()
        assert made.created is not None
        assert sorted(made.created) == ["fits", "whole"]
        assert made.not_created is not None
        assert list(made.not_created) == ["bad"]
        _, uploaded = by_reference.expect_all()
        assert uploaded.created is not None
        assert list(uploaded.created) == ["k"]

    asyncio.run(scenario())


def test_a_lookup_in_a_type_the_server_cannot_look_in_fails() -> None:
    async def scenario() -> None:
        async with with_blobs(blob_server()) as session:
            response = await session.execute(Blob.lookup(["b1"], ["PushSubscription"]))

        failure = response.get(BlobLookupResponse)
        assert isinstance(failure, MethodError)
        assert failure.details["type"] == "unknownDataType"

    asyncio.run(scenario())


def test_a_request_of_a_capability_the_server_dropped_is_refused_whole() -> None:
    async def scenario() -> None:
        server = blob_server()
        async with with_blobs(server) as session:
            # Until the session resource is fetched again, the session can't know.
            server.blob = None
            with pytest.raises(JMAPYRequestError) as refused:
                _ = await session.execute(Blob.get(["b1"]))

        assert (refused.value.status, refused.value.type) == (400, UNKNOWN_CAPABILITY)

    asyncio.run(scenario())


def test_a_call_of_a_capability_without_a_primary_account_names_one() -> None:
    async def scenario() -> None:
        async with connected(FakeJMAPServer()) as session:
            with pytest.raises(ValueError, match="no primary account for") as missing:
                _ = await session.execute(
                    MethodChain[dict[str, object]](
                        [
                            MethodCall(
                                "Core/echo",
                                {"accountId": DEFAULT},
                                "c1",
                                dict[str, object],
                                None,
                            )
                        ]
                    )
                )

        assert CORE_URN in str(missing.value)

    asyncio.run(scenario())
