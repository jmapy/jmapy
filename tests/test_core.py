# Copyright (c) 2026 Nathan Zilora
# SPDX-License-Identifier: MIT

import asyncio
import json
import logging
import re
from typing import TYPE_CHECKING, Any, ClassVar
from urllib.parse import parse_qs, urlsplit

import pytest
from aiohttp import ClientTimeout

import jmapy.capability.core.eventsource as eventsource_module
from jmapy.auth import BasicLogin
from jmapy.capability.blob import Blob
from jmapy.models import SessionResponse
from jmapy.orm.base import DataType, MethodCall, MethodChain
from jmapy.orm.copy import BlobCopyResponse
from jmapy.repository import Repository
from jmapy.session import JMAPSession, start_session
from tests.fakes import (
    ACCOUNT,
    EMAIL,
    PASSWORD,
    FakeEventSources,
    FakeJMAPServer,
    Note,
    NotesCapability,
    connected,
    eventually,
    message,
    serve,
    session_resource,
    state_change,
)

if TYPE_CHECKING:
    from jmapy.capability.core.push import StateChange


def test_blob_copy_names_the_accounts_and_blobs() -> None:
    [call] = Blob.copy("a2", ACCOUNT, ["b1", "b2"]).calls

    assert call.method_name == "Blob/copy"
    assert call.args == {
        "fromAccountId": "a2",
        "accountId": ACCOUNT,
        "blobIds": ["b1", "b2"],
    }
    assert call.resp_cls is BlobCopyResponse


def test_blobs_are_copied_between_accounts() -> None:
    async def scenario() -> None:
        async with connected(FakeJMAPServer()) as session:
            uploaded = await session.upload(b"x")
            assert uploaded.blob_id is not None
            response = await session.execute(
                Blob.copy("a2", ACCOUNT, [uploaded.blob_id, "gone"])
            )

        copied = response.expect_first()
        assert (copied.from_account_id, copied.account_id) == ("a2", ACCOUNT)
        assert copied.copied == {"b1": "b1-copy"}
        assert copied.not_copied is not None
        assert copied.not_copied["gone"].type == "blobNotFound"

    asyncio.run(scenario())


def test_unknown_methods_come_back_as_errors() -> None:
    async def scenario() -> None:
        async with connected(FakeJMAPServer()) as session:
            response = await session.execute(
                MethodChain[dict[str, object]](
                    [MethodCall("Note/import", {}, "c1", dict[str, object], None)]
                )
            )

        [error] = response._responses.method_responses  # pyright: ignore[reportPrivateUsage]  # noqa: SLF001
        assert (error.name, error.data) == ("error", {"type": "unknownMethod"})

    asyncio.run(scenario())


def test_a_session_left_by_an_exception_stops_its_tasks() -> None:
    # Held here, as tasks nothing refers to can be collected before they finish.
    started: set[asyncio.Task[object]] = set()

    async def fail_in_the_block() -> None:
        async with connected(FakeJMAPServer()):
            started.update(asyncio.all_tasks() - {asyncio.current_task()})
            msg = "the block failed"
            raise LookupError(msg)

    async def scenario() -> None:
        with pytest.raises(LookupError, match="the block failed"):
            await fail_in_the_block()

        # Here, as asyncio.run cancels any task left when it ends.
        assert started
        assert all(task.done() for task in started)

    asyncio.run(scenario())


def test_listening_names_the_types_of_strings_and_data_objects(
    sources: FakeEventSources,
) -> None:
    async def scenario() -> None:
        core = offline_session().core
        await core.listen_for("Mailbox", Note(title="x"), Named)
        core.event_source.start()
        await eventually(lambda: bool(sources.opened))
        await core.event_source.stop()

        assert types_of(sources) == ["Mailbox,Note,Thing"]

    asyncio.run(scenario())


class Named(DataType):
    __data_type_name__: ClassVar[str] = "Thing"


def types_of(sources: FakeEventSources) -> list[str]:
    """Return the types each connection to the event source asked for, in order."""
    return [
        parse_qs(urlsplit(source.url).query)["types"][0] for source in sources.opened
    ]


def test_the_types_listened_for_are_those_of_the_program_and_repositories(
    sources: FakeEventSources,
) -> None:
    async def scenario() -> None:
        session = offline_session()
        core = session.core
        core.event_source.start()
        await core.listen_for("Mailbox")
        await eventually(lambda: len(sources.opened) == 1)
        notes = await session.add_repo(Note)
        await eventually(lambda: len(sources.opened) == 2)
        await core.listen_for("Thread")
        await eventually(lambda: len(sources.opened) == 3)
        # The same again changes nothing, so no connection is made for it.
        await core.listen_for("Thread")
        await core.listen_for()
        await eventually(lambda: len(sources.opened) == 4)
        await core.event_source.stop()

        assert types_of(sources) == ["Mailbox", "Mailbox,Note", "Note,Thread", "Note"]
        assert notes.type_name == "Note"

    asyncio.run(scenario())


def test_state_changes_are_heard_for_the_types_asked_for(
    sources: FakeEventSources, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        session = offline_session()
        record = told(monkeypatch, await session.add_repo(Note))
        session.core.event_source.start()
        await eventually(lambda: len(sources.opened) == 1)

        async with session.state_changes("Mailbox", Named) as changes:
            await eventually(lambda: len(sources.opened) == 2)
            source = sources.opened[1]
            source.send(state_change("5", "Mailbox"))
            source.send(state_change("6"))
            source.send(
                json.dumps(
                    {
                        "@type": "StateChange",
                        "changed": {
                            ACCOUNT: {"Note": "7", "Thing": "1"},
                            "a2": {"Note": "3"},
                        },
                    }
                )
            )
            mailboxes, things = await anext(changes), await anext(changes)
            await eventually(lambda: record[-1:] == ["7"])
        # Without the types none asks for now.
        await eventually(lambda: len(sources.opened) == 3)
        await session.core.event_source.stop()

        assert mailboxes.changed == {ACCOUNT: {"Mailbox": "5"}}
        assert things.changed == {ACCOUNT: {"Thing": "1"}}
        assert "types=Mailbox,Note,Thing&" in source.url
        assert "types=Note&" in sources.opened[2].url
        assert record == ["stale", "stale", "6", "7", "stale"]

    asyncio.run(scenario())


def test_state_changes_of_every_type_are_heard_from_every_account(
    sources: FakeEventSources,
) -> None:
    async def scenario() -> None:
        session = offline_session()
        session.core.event_source.start()

        heard: list[StateChange] = []
        async with session.state_changes() as changes:
            await eventually(lambda: bool(sources.opened))
            sources.opened[0].send(state_change("5", "Mailbox", "a2"))
            async for change in changes:
                heard.append(change)
                break
        await session.core.event_source.stop()

        assert [change.changed for change in heard] == [{"a2": {"Mailbox": "5"}}]
        assert "types=*&" in sources.opened[0].url
        # Nothing was left to listen for, so it was left as it was.
        assert len(sources.opened) == 1

    asyncio.run(scenario())


def test_state_changes_end_when_the_session_stops() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        async with serve(server) as endpoint:
            session = await start_session(
                BasicLogin(EMAIL, PASSWORD),
                NotesCapability,
                jmap_session_endpoint=endpoint,
            )
            async with session.state_changes(Note) as changes:
                async with session:
                    await eventually(lambda: bool(server.event_requests))
                    _ = server.add_note("Groceries")
                    heard = await anext(changes)
                    waiting = asyncio.ensure_future(anext(changes))
                    await asyncio.sleep(0)
                with pytest.raises(StopAsyncIteration):
                    _ = await waiting
                with pytest.raises(StopAsyncIteration):
                    _ = await anext(changes)

        assert heard.changed == {ACCOUNT: {"Note": "1"}}
        assert server.event_requests[0]["types"] == "Note"

    asyncio.run(scenario())


def test_a_session_without_its_event_source_hears_only_pushes() -> None:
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
            session.state_changes(Note) as changes,
        ):
            _ = await session.receive_push(state_change("5", "Mailbox").encode())
            _ = await session.receive_push(state_change("6").encode())
            heard = await anext(changes)
            # Ended by the block's end, which comes before the session's.
            waiting = asyncio.ensure_future(anext(changes))
            await asyncio.sleep(0)
        with pytest.raises(StopAsyncIteration):
            _ = await waiting

        assert heard.changed == {ACCOUNT: {"Note": "6"}}
        assert server.event_requests == []

    asyncio.run(scenario())


def test_a_connection_that_goes_silent_is_made_again(
    sources: FakeEventSources,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def scenario() -> None:
        caplog.set_level(logging.WARNING, "jmapy.capability.core")
        session = offline_session()
        session.core.push_retry_delay = 0.01
        record = told(monkeypatch, await session.add_repo(Note))
        session.core.event_source.start()
        await eventually(lambda: bool(sources.opened))
        first = sources.opened[0]

        # One that can't be read changes nothing; one that can, the wait.
        first.events.put_nowait(message("not json", "ping"))
        first.ping(0.02)
        await eventually(lambda: len(sources.opened) == 2)
        await session.core.event_source.stop()

        assert first.closed
        assert record == ["stale", "stale"]
        assert "sent nothing for 0.04s" in caplog.text
        assert "ping=15" in first.url

    asyncio.run(scenario())


def test_a_connection_without_pings_is_never_taken_for_dead(
    sources: FakeEventSources,
) -> None:
    async def scenario() -> None:
        session = offline_session()
        session.core.push_ping = 0
        _ = await session.add_repo(Note)
        session.core.event_source.start()
        await eventually(lambda: bool(sources.opened))
        # A server that says it won't ping.
        sources.opened[0].ping(0)
        await asyncio.sleep(0.05)
        await session.core.event_source.stop()

        assert len(sources.opened) == 1
        assert "ping=0" in sources.opened[0].url

    asyncio.run(scenario())


def test_a_connection_closed_after_a_change_is_made_again_at_once(
    sources: FakeEventSources,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def scenario() -> None:
        caplog.set_level(logging.WARNING, "jmapy.capability.core")
        monkeypatch.setattr(eventsource_module, "_QUICK_CLOSE", 0)
        session = offline_session()
        session.core.push_close_after_state = True
        session.core.push_retry_delay = 60
        record = told(monkeypatch, await session.add_repo(Note))
        session.core.event_source.start()
        await eventually(lambda: bool(sources.opened))

        sources.opened[0].send(state_change("5"))
        sources.opened[0].drop()
        await eventually(lambda: len(sources.opened) == 2)
        await session.core.event_source.stop()

        assert "closeafter=state" in sources.opened[0].url
        assert record == ["stale", "5", "stale"]
        assert caplog.text == ""

    asyncio.run(scenario())


def test_a_connection_closed_after_a_change_at_once_again_waits(
    sources: FakeEventSources, caplog: pytest.LogCaptureFixture
) -> None:
    async def scenario() -> None:
        caplog.set_level(logging.WARNING, "jmapy.capability.core")
        session = offline_session()
        session.core.push_close_after_state = True
        session.core.push_retry_delay = 0.1
        _ = await session.add_repo(Note)
        session.core.event_source.start()
        await eventually(lambda: bool(sources.opened))
        loop = asyncio.get_running_loop()

        # As a server that pushes the state as each connection starts would.
        dropped = loop.time()
        sources.opened[0].send(state_change("5"))
        sources.opened[0].drop()
        await eventually(lambda: len(sources.opened) == 2)
        waited = loop.time() - dropped
        await session.core.event_source.stop()

        assert waited >= 0.1
        assert caplog.text == ""

    asyncio.run(scenario())


def test_the_event_source_pings_and_closes_as_asked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        monkeypatch.setattr(eventsource_module, "_QUICK_CLOSE", 0)
        server = FakeJMAPServer()
        server.ping_interval = 0.05
        async with connected(server) as session:
            session.core.push_close_after_state = True
            session.core.push_retry_delay = 0.01
            notes = await session.add_repo(Note)
            await eventually(lambda: session.core.push_connected)
            _ = server.add_note("Groceries")
            await eventually(lambda: len(server.event_requests) == 2)
            # A dead connection: it stays open, but sends nothing.
            server.hush()
            await eventually(lambda: len(server.event_requests) == 3)
            titles = [note.title for note in await notes.get_all()]

        assert server.event_requests[0] == {
            "types": "Note",
            "closeafter": "state",
            "ping": "15",
        }
        assert titles == ["Groceries"]

    asyncio.run(scenario())


def offline_session() -> JMAPSession:
    """Return a session that isn't entered, on a server nothing connects to."""
    values = SessionResponse.model_validate(
        session_resource("https://jmap.example.com")
    )
    return JMAPSession(BasicLogin(EMAIL, PASSWORD), values, NotesCapability)


def told(monkeypatch: pytest.MonkeyPatch, repository: Repository[Any]) -> list[str]:
    """Record what the session tells `repository` from now on: states, or "stale"."""
    record: list[str] = []
    new_state, mark_stale = repository.new_state, repository.mark_stale

    async def note_state(state: str) -> None:
        record.append(state)
        await new_state(state)

    def note_stale() -> None:
        record.append("stale")
        mark_stale()

    monkeypatch.setattr(repository, "new_state", note_state)
    monkeypatch.setattr(repository, "mark_stale", note_stale)
    return record


def test_the_listener_stops_before_anything_is_subscribed(
    sources: FakeEventSources,
) -> None:
    async def scenario() -> None:
        session = offline_session()
        session.core.event_source.start()
        await asyncio.sleep(0)
        await session.core.event_source.stop()

        assert sources.opened == []
        assert not session.core.push_connected

    asyncio.run(scenario())


def test_pushed_states_reach_the_repository_of_their_account_and_type(
    sources: FakeEventSources, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        session = offline_session()
        notes = await session.add_repo(Note)
        record = told(monkeypatch, notes)
        session.core.event_source.start()
        await eventually(lambda: bool(sources.opened))
        [source] = sources.opened

        source.send(state_change("7", account="a2"))
        source.send(state_change("8", data_type="Mailbox"))
        # A ping only keeps the connection open.
        source.events.put_nowait(message('{"@type": "Ping", "interval": 15}', "ping"))
        source.send(state_change("9"))
        await eventually(lambda: record == ["stale", "9"])
        await session.core.event_source.stop()

        assert source.url == (
            "https://jmap.example.com/events/?types=Note&closeafter=no&ping=15"
        )
        assert source.http_kwargs == {
            "retry_maximum": 0,
            "middlewares": [session.auth.middleware],
            "raise_for_status": True,
            # A total would end the stream, as aiohttp's default does at 5 minutes.
            "timeout": ClientTimeout(total=None, sock_connect=30),
        }
        assert source.closed
        assert not session.core.push_connected

    asyncio.run(scenario())


def test_a_state_change_that_cannot_be_read_is_passed_over(
    sources: FakeEventSources,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def scenario() -> None:
        caplog.set_level(logging.WARNING, "jmapy.capability.core")
        session = offline_session()
        record = told(monkeypatch, await session.add_repo(Note))
        session.core.event_source.start()
        await eventually(lambda: bool(sources.opened))
        [source] = sources.opened

        source.send("not json")
        source.send(json.dumps({"@type": "StateChange", "changed": "everything"}))
        source.send(state_change("9"))
        await eventually(lambda: record == ["stale", "9"])
        assert session.core.push_connected
        await session.core.event_source.stop()

        # Over the same connection: the next one it pushed was still heard.
        assert len(sources.opened) == 1
        assert caplog.text.count("pushed a state change that can't be read") == 2
        assert "not json" in caplog.text

    asyncio.run(scenario())


def test_changing_the_types_while_connected_reconnects(
    sources: FakeEventSources, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        session = offline_session()
        notes = await session.add_repo(Note)
        record = told(monkeypatch, notes)
        session.core.event_source.start()
        # add_repo asked for Note.
        await eventually(lambda: bool(sources.opened))

        await session.core.listen_for("Note", "Mailbox")
        await eventually(lambda: len(sources.opened) == 2)
        old, new = sources.opened
        new.send(state_change("5"))
        await eventually(lambda: record[-1:] == ["5"])
        await session.core.event_source.stop()

        assert old.closed
        assert new.closed

    asyncio.run(scenario())


def test_changing_the_types_as_an_event_arrives_reconnects(
    sources: FakeEventSources, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        session = offline_session()
        notes = await session.add_repo(Note)
        record = told(monkeypatch, notes)
        session.core.event_source.start()
        await eventually(lambda: bool(sources.opened))

        sources.opened[0].send(state_change("3"))
        await session.core.listen_for("Note", "Mailbox")
        await eventually(lambda: len(sources.opened) == 2)
        # The old connection's last event isn't lost to the change.
        assert record == ["stale", "3", "stale"]
        sources.opened[1].events.put_nowait(message(state_change("4")))
        await eventually(lambda: record[-1:] == ["4"])
        await session.core.event_source.stop()

        assert "types=Note,Mailbox" in sources.opened[1].url or (
            "types=Mailbox,Note" in sources.opened[1].url
        )
        assert sources.opened[1].closed

    asyncio.run(scenario())


def retry_delays(caplog: pytest.LogCaptureFixture) -> list[str]:
    """List the waits before each push connection tried again, as logged."""
    return [
        match.group(1)
        for record in caplog.records
        if (match := re.search(r"trying again in (\S+)s", record.getMessage()))
    ]


def test_a_push_connection_that_fails_or_drops_is_made_again(
    sources: FakeEventSources,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def scenario() -> None:
        caplog.set_level(logging.WARNING, "jmapy.capability.core")
        session = offline_session()
        session.core.push_retry_delay = 0.01
        session.core.push_retry_maximum = 0.03
        notes = await session.add_repo(Note)
        record = told(monkeypatch, notes)
        sources.failures = 3
        session.core.event_source.start()

        await eventually(lambda: len(sources.opened) == 4)
        assert session.core.push_connected
        # It caught up on nothing while there was no connection.
        assert record == ["stale"]

        sources.opened[3].send(state_change("4"))
        sources.opened[3].drop()
        await eventually(lambda: len(sources.opened) == 5)
        sources.opened[4].drop()
        await eventually(lambda: len(sources.opened) == 6)
        await session.core.event_source.stop()

        assert record == ["stale", "4", "stale", "stale"]
        # Longer after each failure in a row, up to the most; after an event, the
        # first wait again.
        assert retry_delays(caplog) == ["0.01", "0.02", "0.03", "0.01", "0.02"]
        assert all(source.closed for source in sources.opened[3:])
        assert not session.core.push_connected

    asyncio.run(scenario())


def test_a_listener_stops_while_it_waits_to_connect_again(
    sources: FakeEventSources,
) -> None:
    async def scenario() -> None:
        session = offline_session()
        session.core.push_retry_delay = 60
        _ = await session.add_repo(Note)
        sources.failures = 1
        session.core.event_source.start()
        await eventually(lambda: bool(sources.opened))

        async with asyncio.timeout(1):
            await session.core.event_source.stop()

        assert len(sources.opened) == 1

    asyncio.run(scenario())


def test_changing_the_types_while_waiting_to_connect_again_connects_at_once(
    sources: FakeEventSources,
) -> None:
    async def scenario() -> None:
        session = offline_session()
        session.core.push_retry_delay = 60
        _ = await session.add_repo(Note)
        sources.failures = 1
        session.core.event_source.start()
        await eventually(lambda: bool(sources.opened))

        await session.core.listen_for("Note", "Mailbox")
        await eventually(lambda: len(sources.opened) == 2)
        assert session.core.push_connected
        await session.core.event_source.stop()

    asyncio.run(scenario())
