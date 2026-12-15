# Copyright (c) 2026 Nathan Zilora
# SPDX-License-Identifier: MIT

import asyncio
from collections.abc import AsyncGenerator, Coroutine
from contextlib import asynccontextmanager
from typing import ClassVar, Self, assert_type, cast, override
from urllib.parse import unquote

import pytest
from aiohttp import ClientResponseError
from pydantic import BaseModel
from pydantic.alias_generators import to_camel

from jmapy.auth import BasicLogin
from jmapy.capability.base import CapabilityType
from jmapy.capability.core import Core, CoreCapability
from jmapy.errors import (
    CapabilityNotSupportedError,
    JMAPYError,
    JMAPYLimitError,
    JMAPYSessionError,
)
from jmapy.models import ID
from jmapy.orm.base import (
    DEFAULT,
    AnyChain,
    DataType,
    MethodCall,
    MethodChain,
    Reference,
)
from jmapy.orm.set import SetResponse
from jmapy.session import JMAPSession, start_session
from tests.fakes import (
    ACCOUNT,
    CORE_URN,
    EMAIL,
    NOTES_URN,
    PASSWORD,
    FakeJMAPServer,
    Note,
    NotesAccountSettings,
    NotesCapability,
    NotesSettings,
    connected,
    eventually,
    serve,
)


def test_a_session_runs_method_calls_on_the_server() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        async with connected(server) as session:
            response = await session.execute(Core.echo({"abc": 123}).tag("echoed"))

        assert response.get(dict[str, int], "echoed") == {"abc": 123}
        assert response.state == "s1"
        [request] = server.api_requests
        assert request["using"] == [CORE_URN]

    asyncio.run(scenario())


def test_a_session_knows_the_server_urls_and_capabilities() -> None:
    async def scenario() -> None:
        async with connected(FakeJMAPServer()) as session:
            base = session.api_url.removesuffix("/api/")

            assert session.state == "s1"
            assert session.upload_url == f"{base}/upload/{{accountId}}/"
            assert session.download_url.startswith(f"{base}/download/")
            assert session.sse_url.startswith(f"{base}/events/?types=")
            assert isinstance(session.core, CoreCapability)
            assert set(session.capabilities) == {CORE_URN, NOTES_URN}
            assert session.type_registry == {
                "Blob": CORE_URN,
                "Core": CORE_URN,
                "PushSubscription": CORE_URN,
                "Note": NOTES_URN,
            }

    asyncio.run(scenario())


def test_a_wrong_password_fails_to_start_a_session() -> None:
    async def scenario() -> None:
        with pytest.raises(JMAPYSessionError, match="No JMAP Session APIs") as error:
            async with connected(FakeJMAPServer(), password="wrong"):  # noqa: S106
                pass

        assert error.value.login_refused

    asyncio.run(scenario())


def test_method_calls_go_to_the_primary_account_unless_told_otherwise() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        async with connected(server) as session:
            _ = await session.execute(
                Note.set(create={"k1": Note(title="Shopping")}).then(
                    Note.get(account_id="other")
                )
            )

        [request] = server.api_requests
        assert request["methodCalls"] == [
            [
                "Note/set",
                {"accountId": ACCOUNT, "create": {"k1": {"title": "Shopping"}}},
                request["methodCalls"][0][2],
            ],
            [
                "Note/get",
                {"accountId": "other", "ids": None},
                request["methodCalls"][1][2],
            ],
        ]

    asyncio.run(scenario())


def test_created_notes_come_back_from_the_server() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        async with connected(server) as session:
            created = await session.execute(
                Note.set(create={"k1": Note(title="Shopping")})
            )
            [note_id] = server.notes
            fetched = await session.execute(Note.get([note_id]))

        result = created.expect_first()
        assert isinstance(result, SetResponse)
        assert set(result.created or {}) == {"k1"}
        [note] = fetched.expect_first().list
        assert (note.id, note.title) == (note_id, "Shopping")

    asyncio.run(scenario())


def test_settings_come_from_the_session_resource_and_are_cached() -> None:
    async def scenario() -> None:
        async with connected(FakeJMAPServer()) as session:
            notes = session.capabilities[NOTES_URN]
            assert isinstance(notes, NotesCapability)
            settings = notes.settings
            account_settings = notes.account_settings(ACCOUNT)

            assert isinstance(settings, NotesSettings)
            assert isinstance(account_settings, NotesAccountSettings)
            assert (settings.max_notes, account_settings.can_share) == (100, True)
            assert session.core.settings.max_concurrent_requests == 4
            assert notes.settings is settings
            assert notes.account_settings(ACCOUNT) is account_settings

    asyncio.run(scenario())


def echo(session: JMAPSession) -> Coroutine[object, object, object]:
    return session.execute(Core.echo({"n": 1}))


def test_a_changed_session_resource_is_fetched_again() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        async with connected(server) as session:
            notes = session.capabilities[NOTES_URN]
            assert isinstance(notes, NotesCapability)
            settings = notes.settings
            _ = await echo(session)
            assert server.session_requests == 1

            server.session_state = "s2"
            server.max_objects_in_get = 50
            # Two requests that come back with the new state fetch it once.
            _ = await asyncio.gather(echo(session), echo(session))
            _ = await echo(session)

            assert session.state == "s2"
            assert server.session_requests == 2
            assert session.core.settings.max_objects_in_get == 50
            # Settings are read again from the new resource.
            assert notes.settings is not settings
            assert notes.settings == settings

    asyncio.run(scenario())


def test_new_limits_of_requests_at_once_take_effect() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        server.api_delay = 0.05
        async with connected(server) as session:

            async def three_at_once() -> int:
                server.most_in_flight = 0
                _ = await asyncio.gather(*(echo(session) for _ in range(3)))
                return server.most_in_flight

            assert await three_at_once() == 3
            server.session_state = "s2"
            server.max_concurrent_requests = 1
            _ = await echo(session)
            assert await three_at_once() == 1

    asyncio.run(scenario())


def test_a_session_resource_that_cannot_be_fetched_again_is_kept(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        async with connected(server) as session:
            server.session_state = "s2"
            server.session_failure = 503
            _ = await echo(session)
            # Not asked again for the same state.
            _ = await echo(session)
            assert (session.state, server.session_requests) == ("s1", 2)
            assert "Couldn't fetch the changed session resource" in caplog.text

            server.session_failure = None
            server.session_state = "s3"
            _ = await echo(session)
            assert session.state == "s3"

    asyncio.run(scenario())


def test_values_overwritten_stay_so_when_the_resource_is_fetched_again() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        async with serve(server) as endpoint:
            api = endpoint.replace("/.well-known/jmap", "/api/?overwritten")
            async with start_session(
                BasicLogin(EMAIL, PASSWORD),
                NotesCapability,
                jmap_session_endpoint=endpoint,
                overwrite_session={"api_url": api},
            ) as session:
                server.session_state = "s2"
                _ = await echo(session)

                assert (session.state, session.api_url) == ("s2", api)
                assert session.session_url == endpoint

    asyncio.run(scenario())


def test_a_session_fetches_its_resource_again_when_told_to() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        async with serve(server) as endpoint:
            session = await start_session(
                BasicLogin(EMAIL, PASSWORD), jmap_session_endpoint=endpoint
            )
            server.session_state = "s2"
            server.max_concurrent_requests = 1
            # Not running: it takes the new limits when it starts.
            await session.refetch()
            async with session:
                assert session.state == "s2"
                assert session.core.settings.max_concurrent_requests == 1
                _ = await echo(session)

    asyncio.run(scenario())


def test_a_session_without_a_session_url_keeps_the_resource_it_was_given() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        async with connected(server) as session:
            values = session._values  # pyright: ignore[reportPrivateUsage]  # noqa: SLF001
            server.session_state = "s2"
            async with JMAPSession(session.auth, values, NotesCapability) as bare:
                _ = await echo(bare)

                assert (bare.state, bare.session_url) == ("s1", None)
                with pytest.raises(ValueError, match="no session_url"):
                    await bare.refetch()
            assert server.session_requests == 1

    asyncio.run(scenario())


def test_the_event_source_connects_again_when_it_moves() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        async with connected(server) as session:
            notes = await session.add_repo(Note)
            await eventually(lambda: session.core.push_connected)
            server.events_path = "/v2/events/"
            server.session_state = "s2"
            _ = await echo(session)

            await eventually(lambda: server.event_paths[-1:] == ["/v2/events/"])
            await eventually(lambda: session.core.push_connected)
            assert server.event_paths == ["/events/", "/v2/events/"]
            assert server.event_requests[-1]["types"] == notes.type_name

    asyncio.run(scenario())


def test_a_session_can_go_without_the_event_source() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        async with (
            serve(server) as endpoint,
            start_session(
                BasicLogin(EMAIL, PASSWORD),
                NotesCapability,
                jmap_session_endpoint=endpoint,
                enable_sse=False,
            ) as session,
        ):
            notes = await session.add_repo(Note)
            _ = await notes.get_all()
            # Time enough for it to connect, were it to.
            await asyncio.sleep(0.05)

            assert not session.core.enable_sse
            assert server.event_requests == []
            # Nothing pushes the notes' changes: every read asks for them.
            assert notes.need_sync

    asyncio.run(scenario())


def test_a_session_entered_again_listens_for_its_types_again() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        async with serve(server) as endpoint:
            session = await start_session(
                BasicLogin(EMAIL, PASSWORD),
                NotesCapability,
                jmap_session_endpoint=endpoint,
            )
            # Before it is entered, as well.
            notes = await session.add_repo(Note)
            for _ in range(2):
                async with session:
                    await eventually(lambda: session.core.push_connected)

        assert [query["types"] for query in server.event_requests] == [
            notes.type_name
        ] * 2

    asyncio.run(scenario())


def test_settings_of_a_capability_the_server_lacks_raise() -> None:
    async def scenario() -> None:
        async with connected(FakeJMAPServer()) as session:
            with pytest.raises(CapabilityNotSupportedError, match="urn:example:other"):
                _ = session.setting("urn:example:other", NotesSettings)

    asyncio.run(scenario())


def test_a_session_runs_requests_only_while_entered() -> None:
    async def scenario() -> None:
        async with connected(FakeJMAPServer()) as session:
            with pytest.raises(RuntimeError, match="already running"):
                _ = await session.__aenter__()

        with pytest.raises(RuntimeError, match="has not started"):
            _ = await session.execute(Core.echo({"a": 1}))

    asyncio.run(scenario())


class Attachment(DataType):
    blob_id: Reference[Self, ID] = Reference[Self, ID](ID)


def test_blobs_upload_and_download_through_the_session() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        async with connected(server) as session:
            uploaded = await session.upload(b"From: a@b.c\r\n\r\nhi\r\n")
            elsewhere = await session.upload(b"other", "a2")
            assert uploaded.blob_id is not None
            attachment = Attachment(blob_id=uploaded.blob_id)
            by_id = [b async for b in session.download(uploaded.blob_id)]
            by_object = [b async for b in session.download(attachment, ACCOUNT)]
            with pytest.raises(ClientResponseError) as missing:
                _ = [b async for b in session.download("nope")]

        assert (uploaded.account_id, uploaded.size) == (ACCOUNT, 19)
        assert uploaded.type == "application/octet-stream"
        assert elsewhere.account_id == "a2"
        assert server.blobs == {
            "b1": b"From: a@b.c\r\n\r\nhi\r\n",
            "b2": b"other",
        }
        assert b"".join(by_id) == b"".join(by_object) == server.blobs["b1"]
        assert missing.value.status == 404

    asyncio.run(scenario())


def test_downloads_come_in_chunks() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        server.blobs["b1"] = b"0123456789"
        async with connected(server) as session:
            chunks: AsyncGenerator[bytes] = session.core.download_blob(
                "b1", ACCOUNT, chunk_size=4
            )
            blocks = [b async for b in chunks]

        assert b"".join(blocks) == b"0123456789"
        assert all(len(block) <= 4 for block in blocks)

    asyncio.run(scenario())


def test_a_session_can_be_built_without_the_core_capability_listed() -> None:
    async def scenario() -> None:
        async with connected(FakeJMAPServer()) as session:
            values = session._values  # pyright: ignore[reportPrivateUsage]  # noqa: SLF001
            bare = JMAPSession(session.auth, values, NotesCapability)

        assert isinstance(bare.core, CoreCapability)

    asyncio.run(scenario())


def test_a_session_names_the_primary_account_of_a_capability() -> None:
    async def scenario() -> None:
        async with connected(FakeJMAPServer()) as session:
            assert session.primary_account(NotesCapability) == ACCOUNT
            assert session.primary_account(NOTES_URN) == ACCOUNT
            assert session.primary_account(CORE_URN) is None

    asyncio.run(scenario())


def test_a_server_with_relative_urls_is_reached_through_its_session_url() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        server.relative_urls = True
        async with connected(server) as session:
            response = await session.execute(Core.echo({"abc": 1}))

        assert session.api_url.startswith("http://127.0.0.1:")
        assert response.expect_first() == {"abc": 1}

    asyncio.run(scenario())


def test_entering_a_session_start_runs_the_session_for_the_block() -> None:
    async def scenario() -> None:
        async with serve(FakeJMAPServer()) as endpoint:
            async with start_session(
                BasicLogin(EMAIL, PASSWORD),
                NotesCapability,
                jmap_session_endpoint=endpoint,
            ) as session:
                _ = assert_type(session, JMAPSession)
                response = await session.execute(Core.echo({"n": 1}))

            with pytest.raises(RuntimeError, match="has not started"):
                _ = await session.execute(Core.echo({"n": 2}))

        assert response.expect_first() == {"n": 1}

    asyncio.run(scenario())


def test_awaiting_a_session_start_gives_the_session_to_enter_later() -> None:
    async def scenario() -> None:
        async with serve(FakeJMAPServer()) as endpoint:
            session = await start_session(
                BasicLogin(EMAIL, PASSWORD),
                NotesCapability,
                jmap_session_endpoint=endpoint,
            )
            _ = assert_type(session, JMAPSession)
            async with session:
                response = await session.execute(Core.echo({"n": 1}))

        assert response.expect_first() == {"n": 1}

    asyncio.run(scenario())


def test_a_session_start_is_a_coroutine_too() -> None:
    login = BasicLogin(EMAIL, PASSWORD)
    endpoint = "https://jmap.example.com/.well-known/jmap"

    thrown = start_session(login, jmap_session_endpoint=endpoint)
    closed = start_session(login, jmap_session_endpoint=endpoint)

    assert asyncio.iscoroutine(thrown)
    with pytest.raises(LookupError, match="stop"):
        _ = thrown.throw(LookupError("stop"))
    closed.close()
    with pytest.raises(RuntimeError, match="cannot reuse already awaited"):
        _ = closed.send(None)


class FailingNotes(NotesCapability):
    """Notes that can't start, as a capability whose setup fails."""

    @override
    @asynccontextmanager
    async def lifespan(self) -> AsyncGenerator[None]:
        msg = "notes cannot start"
        raise LookupError(msg)
        yield  # pyright: ignore[reportUnreachable]


def test_a_capability_that_cannot_start_stops_those_that_did() -> None:
    async def enter(session: JMAPSession) -> None:
        async with session:
            pass

    async def scenario() -> None:
        async with serve(FakeJMAPServer()) as endpoint:
            session = await start_session(
                BasicLogin(EMAIL, PASSWORD),
                FailingNotes,
                jmap_session_endpoint=endpoint,
            )
            before = asyncio.all_tasks()

            with pytest.raises(LookupError, match="notes cannot start"):
                await enter(session)
            # Core started, and stopped again.
            assert asyncio.all_tasks() - before == set()
            # Nor is the session left running, to refuse the next start.
            with pytest.raises(LookupError, match="notes cannot start"):
                await enter(session)

    asyncio.run(scenario())


class TalkingNotes(NotesCapability):
    """Notes that make requests as they start and as they stop."""

    def __init__(self, session: JMAPSession) -> None:
        super().__init__(session)
        self.said: list[dict[str, str]] = []

    async def _say(self, when: str) -> None:
        response = await self.session.execute(Core.echo({"when": when}))
        self.said.append(response.expect_first())

    @override
    @asynccontextmanager
    async def lifespan(self) -> AsyncGenerator[None]:
        await self._say("starting")
        yield
        await self._say("stopping")


def test_core_serves_the_other_capabilities_as_they_start_and_stop() -> None:
    async def scenario() -> TalkingNotes:
        async with (
            serve(FakeJMAPServer()) as endpoint,
            start_session(
                BasicLogin(EMAIL, PASSWORD),
                TalkingNotes,
                jmap_session_endpoint=endpoint,
            ) as session,
        ):
            notes = session.capabilities[NOTES_URN]
        return cast("TalkingNotes", notes)

    notes = asyncio.run(asyncio.wait_for(scenario(), timeout=5))

    assert notes.said == [{"when": "starting"}, {"when": "stopping"}]


def test_stopping_a_session_that_has_not_started_does_nothing() -> None:
    async def scenario() -> None:
        async with serve(FakeJMAPServer()) as endpoint:
            session = await start_session(
                BasicLogin(EMAIL, PASSWORD), jmap_session_endpoint=endpoint
            )
            assert await session.__aexit__(None, None, None) is False

    asyncio.run(scenario())


OWNER_URN = "urn:ietf:params:jmap:principals:owner"


class OwnerSettings(BaseModel):
    principal_id: str

    model_config = {"alias_generator": to_camel}  # pyright: ignore[reportUnannotatedClassAttribute]


def test_a_session_names_its_user_and_their_accounts() -> None:
    async def scenario() -> None:
        async with connected(FakeJMAPServer()) as session:
            accounts = session.accounts

        assert session.username == EMAIL
        assert list(accounts) == [ACCOUNT]
        assert accounts[ACCOUNT].name == EMAIL
        assert accounts[ACCOUNT].is_personal
        assert not accounts[ACCOUNT].is_read_only
        with pytest.raises(TypeError):
            cast("dict[str, object]", accounts)["a2"] = accounts[ACCOUNT]

    asyncio.run(scenario())


def test_an_account_can_have_a_capability_the_session_has_not() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        server.account_capabilities = {OWNER_URN: {"principalId": "p1"}}
        async with connected(server) as session:
            owner = session.setting(OWNER_URN, OwnerSettings, ACCOUNT)
            with pytest.raises(CapabilityNotSupportedError) as of_session:
                _ = session.setting(OWNER_URN, OwnerSettings)
            with pytest.raises(CapabilityNotSupportedError) as of_account:
                _ = session.setting(NOTES_URN, NotesAccountSettings, "a2")

        assert owner.principal_id == "p1"
        assert of_session.value.account is None
        assert of_account.value.account == "a2"
        assert str(of_account.value) == (
            f"The account a2 does not support the capability {NOTES_URN}"
        )

    asyncio.run(scenario())


class Setting(DataType):
    """A data type of a capability that the server names only in its account."""


class AccountOnlyCapability(CapabilityType[JMAPSession, BaseModel, BaseModel]):
    URN: ClassVar[str] = "urn:example:account-only"
    DATA_TYPES: ClassVar[tuple[type[Setting]]] = (Setting,)  # pyright: ignore[reportIncompatibleVariableOverride]
    SessionInformation: ClassVar[type[BaseModel]] = BaseModel
    AccountInformation: ClassVar[type[BaseModel]] = BaseModel

    def __init__(self, session: JMAPSession) -> None:  # pyright: ignore[reportMissingSuperCall]
        self.session: JMAPSession = session
        self.checked: list[list[str]] = []
        """The methods of each request this was asked to check."""

    @override
    @asynccontextmanager
    async def lifespan(self) -> AsyncGenerator[None]:
        yield

    @override
    def check_request(self, methods: AnyChain) -> None:
        self.checked.append([call.method_name for call in methods.calls])


def test_a_capability_named_only_in_an_account_is_the_servers() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        server.account_capabilities = {AccountOnlyCapability.URN: {}}
        async with (
            serve(server) as endpoint,
            start_session(
                BasicLogin(EMAIL, PASSWORD),
                AccountOnlyCapability,
                jmap_session_endpoint=endpoint,
            ) as session,
        ):
            assert session.supports(AccountOnlyCapability)
            assert not session.supports("urn:example:other")
            # Only the capabilities a request uses check it.
            _ = await session.execute(Core.echo({"n": 1}))
            # Sent, not refused as of a capability the server hasn't.
            _ = await session.execute(
                MethodChain[dict[str, object]](
                    [
                        MethodCall(
                            "Setting/get",
                            {"accountId": ACCOUNT},
                            "c1",
                            dict[str, object],
                            None,
                        )
                    ]
                )
            )

            capability = session.capabilities[AccountOnlyCapability.URN]

        assert isinstance(capability, AccountOnlyCapability)
        assert capability.checked == [["Setting/get"]]
        echo, request = server.api_requests
        assert echo["using"] == [CORE_URN]
        assert request["using"] == [AccountOnlyCapability.URN, CORE_URN]

    asyncio.run(scenario())


def test_a_session_gives_a_capability_as_its_own_type() -> None:
    async def scenario() -> None:
        async with connected(FakeJMAPServer()) as session:
            notes = session.capability(NotesCapability)
            core = session.capability(CoreCapability)
            # Named with the session's type, as an annotation names it.
            same = session.capability(CoreCapability[JMAPSession])

            _ = assert_type(notes, NotesCapability)
            _ = assert_type(core, CoreCapability[JMAPSession])
            assert notes is session.capabilities[NOTES_URN]
            assert core is same is session.core
            assert notes.settings.max_notes == 100
            with pytest.raises(JMAPYError, match="wasn't started with Account"):
                _ = session.capability(AccountOnlyCapability)

    asyncio.run(scenario())


def test_requests_ask_for_the_languages_given() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        async with connected(server) as session:
            assert session.accept_language is None
            _ = await session.execute(Core.echo({"n": 1}))
            session.accept_language = "de, en;q=0.5"
            _ = await session.execute(Core.echo({"n": 1}))

        plain, localised = server.api_headers
        assert "Accept-Language" not in plain
        assert localised["Accept-Language"] == "de, en;q=0.5"
        assert localised["Content-Type"] == "application/json"

    asyncio.run(scenario())


def test_a_session_start_takes_the_languages_to_ask_for() -> None:
    async def scenario() -> None:
        async with (
            serve(FakeJMAPServer()) as endpoint,
            start_session(
                BasicLogin(EMAIL, PASSWORD),
                jmap_session_endpoint=endpoint,
                accept_language="fr",
            ) as session,
        ):
            assert session.accept_language == "fr"

    asyncio.run(scenario())


def test_a_request_refers_to_records_an_earlier_one_created() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        async with connected(server) as session:
            made = await session.execute(
                Note.set(create={"k": Note(title="Draft")}), created_ids={}
            )
            renamed = await session.execute(
                Note.set(update={"#k": {Note.title: "Final"}}),
                created_ids=made.created_ids,
            )
            plain = await session.execute(Core.echo({"n": 1}))

        assert made.created_ids == {"k": "n1"}
        assert renamed.created_ids == {"k": "n1"}
        assert renamed.expect_first().updated == {"n1": None}
        assert server.notes["n1"]["title"] == "Final"
        assert plain.created_ids is None
        assert [r.get("createdIds") for r in server.api_requests] == [
            {},
            {"k": "n1"},
            None,
        ]

    asyncio.run(scenario())


def test_a_chain_with_a_call_twice_is_refused() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        async with connected(server) as session:
            notes = Note.get(["n1"])
            with pytest.raises(ValueError, match="more than once"):
                _ = await session.execute(notes.then(notes))

        assert server.api_requests == []

    asyncio.run(scenario())


def test_requests_name_core_and_the_capabilities_of_their_calls() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        async with connected(server) as session:
            _ = await session.execute(Note.get(["n1"]))
            with pytest.raises(JMAPYError, match="data type 'Mystery'"):
                _ = await session.execute(
                    MethodChain[dict[str, object]](
                        [MethodCall("Mystery/get", {}, "c1", dict[str, object], None)]
                    )
                )
            with pytest.raises(JMAPYError, match="data type 'Mystery'"):
                _ = await session.execute(
                    MethodChain[dict[str, object]](
                        [
                            MethodCall(
                                "Mystery/get",
                                {"accountId": DEFAULT},
                                "c2",
                                dict[str, object],
                                None,
                            )
                        ]
                    )
                )

        [request] = server.api_requests
        # Core too, though no call is of it (RFC 8620 erratum 6606).
        assert request["using"] == sorted([CORE_URN, NOTES_URN])

    asyncio.run(scenario())


def test_requests_over_the_servers_limits_are_not_sent() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        server.limits = {
            "maxCallsInRequest": 2,
            "maxObjectsInSet": 3,
            "maxSizeRequest": 400,
            "maxSizeUpload": 4,
        }
        async with connected(server) as session:
            echo = Core.echo
            with pytest.raises(JMAPYLimitError) as calls:
                _ = await session.execute(
                    echo({"n": 1}).then(echo({"n": 1})).then(echo({"n": 1}))
                )
            with pytest.raises(JMAPYLimitError) as objects:
                _ = await session.execute(
                    Note.set(
                        create={"k": Note(title="x")},
                        update={"n1": {Note.title: "y"}},
                        destroy=["n2", "n3"],
                    )
                )
            with pytest.raises(JMAPYLimitError) as size:
                _ = await session.execute(echo({"text": "x" * 400}))
            with pytest.raises(JMAPYLimitError) as upload:
                _ = await session.upload(b"12345")
            # Those within them, and those given by reference, which it can't count.
            within = await session.execute(
                Note.query().then(
                    lambda found: Note.set(
                        create={"k": Note(title="x")}, destroy=found.ids
                    )
                )
            )
            _ = await session.upload(b"1234")
            # One read from a stream is left to the server to refuse.
            async with (
                session.http_client() as client,
                client.get(
                    f"{session.api_url.removesuffix('/api/')}/download/a1/b1/x"
                ) as download,
            ):
                streamed = await session.upload(download.content)

        assert (calls.value.limit, calls.value.maximum, calls.value.size) == (
            "maxCallsInRequest",
            2,
            3,
        )
        assert (objects.value.limit, objects.value.size) == ("maxObjectsInSet", 4)
        assert size.value.limit == "maxSizeRequest"
        assert size.value.size > 400
        assert (upload.value.limit, upload.value.size) == ("maxSizeUpload", 5)
        assert str(upload.value) == (
            "The size of the upload in bytes is 5, over the server's maxSizeUpload of 4"
        )
        assert isinstance(upload.value, ValueError)
        assert len(server.api_requests) == 1
        assert within.expect_first() is not None
        assert list(server.blobs.values()) == [b"1234", b"1234"]
        assert streamed.size == 4

    asyncio.run(scenario())


def test_blobs_are_uploaded_as_their_type_and_downloaded_by_name() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        async with connected(server) as session:
            typed = await session.upload(b"hi", ACCOUNT, content_type="text/plain")
            assert typed.blob_id is not None
            named = [
                b
                async for b in session.download(
                    typed.blob_id, name="my notes/today.txt", content_type="text/plain"
                )
            ]
            plain = [b async for b in session.download(typed.blob_id)]

        assert typed.type == "text/plain"
        assert b"".join(named) == b"".join(plain) == b"hi"
        # Each value encoded whole, slashes too (RFC 6570, level 1).
        named_path, plain_path = server.downloads
        assert named_path.startswith(f"/download/{ACCOUNT}/b1/my%20notes%2Ftoday.txt?")
        assert unquote(named_path.partition("?accept=")[2]) == "text/plain"
        assert plain_path.startswith(f"/download/{ACCOUNT}/b1/b1?")
        assert (
            unquote(plain_path.partition("?accept=")[2]) == "application/octet-stream"
        )

    asyncio.run(scenario())
