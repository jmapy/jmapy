# Copyright (c) 2026 Nathan Zilora
# SPDX-License-Identifier: MIT

"""The sharing extension (RFC 9670), against the fake server's."""

import asyncio
import datetime as dt
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

import pytest

from jmapy.auth import BasicLogin
from jmapy.cache import KVCache
from jmapy.capability.principals import (
    PRINCIPALS_OWNER_URN,
    PRINCIPALS_URN,
    Entity,
    Principal,
    PrincipalsCapability,
    PrincipalsOwner,
    PrincipalsSessionSettings,
    ShareNotification,
)
from jmapy.errors import CapabilityNotSupportedError
from jmapy.models import Account
from jmapy.orm import and_
from jmapy.orm.filtering import Comparator
from jmapy.session import JMAPSession, start_session
from tests.fakes import (
    ACCOUNT,
    CORE_URN,
    EMAIL,
    JSON,
    NOTES_URN,
    PASSWORD,
    FakeJMAPServer,
    FakeKV,
    NotesCapability,
    serve,
)

SHARED = "a2"
"""An account of the sales team's, which the session doesn't list."""
SHARED_ACCOUNT: JSON = {
    "name": "Sales",
    "isPersonal": False,
    "isReadOnly": True,
    "accountCapabilities": {NOTES_URN: {"canShare": False}},
}
JANE: JSON = {
    "id": "p1",
    "type": "individual",
    "name": "Jane Doe",
    "description": None,
    "email": EMAIL,
    "timeZone": "Europe/Berlin",
    "capabilities": {NOTES_URN: {"accountId": ACCOUNT, "mayShareWith": False}},
    "accounts": {
        ACCOUNT: {
            "name": EMAIL,
            "isPersonal": True,
            "isReadOnly": False,
            "accountCapabilities": {NOTES_URN: {"canShare": True}},
        }
    },
}
JOE: JSON = {
    "id": "p2",
    "type": "individual",
    "name": "Joe Bloggs",
    "description": None,
    "email": "joe.bloggs@example.com",
    "timeZone": "Australia/Melbourne",
    "capabilities": {NOTES_URN: {"accountId": None, "mayShareWith": True}},
    "accounts": None,
}
SALES: JSON = {
    "id": "p3",
    "type": "group",
    "name": "Sales",
    "description": "Everyone who sells",
    "email": None,
    "timeZone": None,
    "capabilities": {},
    "accounts": {SHARED: SHARED_ACCOUNT},
}
SHARED_WITH_JANE: JSON = {
    "id": "n1",
    "created": "2026-03-01T12:00:00Z",
    "changedBy": {"name": "Joe Bloggs", "email": JOE["email"], "principalId": "p2"},
    "objectType": "Mailbox",
    "objectAccountId": SHARED,
    "objectId": "m7",
    "oldRights": None,
    "newRights": {"mayRead": True, "mayWrite": False},
    "name": "Leads",
}
TAKEN_FROM_JANE: JSON = {
    "id": "n2",
    "created": "2026-03-02T08:30:00Z",
    "changedBy": {"name": "The server", "email": None, "principalId": None},
    "objectType": "Mailbox",
    "objectAccountId": SHARED,
    "objectId": "m8",
    "oldRights": {"mayRead": True},
    "newRights": None,
    "name": "Offers",
}


def sharing_server() -> FakeJMAPServer:
    """Return a server with the sharing extension, and Jane as its user."""
    server = FakeJMAPServer()
    server.principals = {p["id"]: dict(p) for p in (JANE, JOE, SALES)}
    return server


@asynccontextmanager
async def sharing(server: FakeJMAPServer) -> AsyncGenerator[JMAPSession]:
    """Start and enter a session with the sharing extension and notes on `server`."""
    async with (
        serve(server) as endpoint,
        start_session(
            BasicLogin(EMAIL, PASSWORD),
            NotesCapability,
            PrincipalsCapability,
            jmap_session_endpoint=endpoint,
        ) as session,
    ):
        yield session


def calls(server: FakeJMAPServer) -> list[tuple[str, JSON]]:
    """Return the name and arguments of each call of the last request."""
    return [(name, args) for name, args, _ in server.api_requests[-1]["methodCalls"]]  # pyright: ignore[reportAny]


def test_an_account_names_the_users_principal_and_the_one_it_belongs_to() -> None:
    async def scenario() -> None:
        async with sharing(sharing_server()) as session:
            principals = session.capability(PrincipalsCapability)

            assert principals.settings == PrincipalsSessionSettings()
            mine = principals.account_settings(ACCOUNT)
            assert mine.current_user_principal_id == "p1"
            assert principals.owner(ACCOUNT) == PrincipalsOwner.model_validate(
                {"accountIdForPrincipal": ACCOUNT, "principalId": "p1"}
            )
            # Its capabilities aren't the session's to tell.
            assert principals.owner(SHARED) is None
            assert session.primary_account(PrincipalsCapability) == ACCOUNT
            assert not session.supports(PRINCIPALS_OWNER_URN.replace("owner", "x"))

    asyncio.run(scenario())


def test_an_account_that_belongs_to_no_principal_names_none() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        # As the account that only keeps the Principals of others may be.
        server.principals = {}
        async with sharing(server) as session:
            principals = session.capability(PrincipalsCapability)

            assert (
                principals.account_settings(ACCOUNT).current_user_principal_id is None
            )
            assert principals.owner(ACCOUNT) is None

    asyncio.run(scenario())


def test_principals_are_found_by_what_the_rfc_filters_on_and_read() -> None:
    async def scenario() -> None:
        server = sharing_server()
        async with sharing(server) as session:
            response = await session.execute(
                Principal.query(
                    filter=and_(
                        Principal.name_contains("Jo"),
                        Principal.email_contains("example"),
                        Principal.text_contains("blog"),
                        Principal.has_account(ACCOUNT, SHARED),
                        Principal.type == "individual",
                        Principal.time_zone == "Australia/Melbourne",
                    )
                ).then(lambda found: Principal.get(found.ids))
            )
            _, got = response.expect_all()
            listed = dict(session.accounts)

        assert server.api_requests[-1]["using"] == sorted([CORE_URN, PRINCIPALS_URN])
        (query, asked), (get, _) = calls(server)
        assert (query, get) == ("Principal/query", "Principal/get")
        # In the account the server names for the extension.
        assert asked == {
            "accountId": ACCOUNT,
            "filter": {
                "operator": "AND",
                "conditions": [
                    {"name": "Jo"},
                    {"email": "example"},
                    {"text": "blog"},
                    {"accountIds": [ACCOUNT, SHARED]},
                    {"type": "individual"},
                    {"timeZone": "Australia/Melbourne"},
                ],
            },
        }

        jane, joe, sales = got.list
        assert (jane.id, jane.type, jane.name) == ("p1", "individual", "Jane Doe")
        assert (jane.email, jane.time_zone, jane.description) == (
            EMAIL,
            "Europe/Berlin",
            None,
        )
        assert jane.capabilities == {
            NOTES_URN: {"accountId": ACCOUNT, "mayShareWith": False}
        }
        # An account, of the type the session gives its own as.
        mine = (jane.accounts or {})[ACCOUNT]
        assert type(mine) is type(listed[ACCOUNT])
        assert (mine.name, mine.is_personal) == (listed[ACCOUNT].name, True)
        assert joe.accounts is None
        assert (joe.capabilities or {})[NOTES_URN]["mayShareWith"] is True
        assert (sales.type, sales.email, sales.description) == (
            "group",
            None,
            "Everyone who sells",
        )
        # One the user is subscribed to nothing in, which the session leaves out.
        assert SHARED not in listed
        theirs = (sales.accounts or {})[SHARED]
        assert isinstance(theirs, Account)
        assert (theirs.name, theirs.is_personal, theirs.is_read_only) == (
            "Sales",
            False,
            True,
        )
        assert theirs.account_capabilities == {NOTES_URN: {"canShare": False}}

    asyncio.run(scenario())


def test_a_principal_the_server_says_little_of_reads_as_far_as_it_goes() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        # All that Stalwart 0.16 gives of one, whatever it is asked for.
        server.principals = {
            "c": {
                "id": "c",
                "type": "individual",
                "name": EMAIL,
                "description": None,
                "email": EMAIL,
            }
        }
        async with sharing(server) as session:
            [me] = (await session.execute(Principal.get())).expect_first().list

        assert (me.id, me.type, me.name, me.email) == ("c", "individual", EMAIL, EMAIL)
        assert (me.description, me.time_zone) == (None, None)
        assert (me.capabilities, me.accounts) == (None, None)
        assert me.to_dict() == {
            **server.principals["c"],
            "timeZone": None,
            "accounts": None,
            "capabilities": None,
        }

    asyncio.run(scenario())


def test_the_user_may_change_their_own_principal_and_the_server_refuses_the_rest() -> (
    None
):
    async def scenario() -> None:
        server = sharing_server()
        async with sharing(server) as session:
            response = await session.execute(
                Principal.set(
                    update={
                        "p1": {
                            Principal.name: "Jane D.",
                            Principal.time_zone: "Europe/Paris",
                        },
                        "p2": {Principal.name: "Joseph"},
                    }
                )
            )
            result = response.expect_first()

        assert calls(server) == [
            (
                "Principal/set",
                {
                    "accountId": ACCOUNT,
                    "update": {
                        "p1": {"name": "Jane D.", "timeZone": "Europe/Paris"},
                        "p2": {"name": "Joseph"},
                    },
                },
            )
        ]
        assert result.updated == {"p1": None}
        assert (result.not_updated or {})["p2"].type == "forbidden"
        principals = server.principals or {}
        assert (principals["p1"]["name"], principals["p1"]["timeZone"]) == (
            "Jane D.",
            "Europe/Paris",
        )
        assert principals["p2"]["name"] == "Joe Bloggs"

    asyncio.run(scenario())


def test_share_notifications_are_found_by_when_and_what_and_read() -> None:
    async def scenario() -> None:
        server = sharing_server()
        server.share_notifications = {
            n["id"]: dict(n) for n in (SHARED_WITH_JANE, TAKEN_FROM_JANE)
        }
        # An hour ahead of UTC, which the filter is sent in.
        since = dt.datetime(2026, 3, 1, 1, tzinfo=dt.timezone(dt.timedelta(hours=1)))
        until = dt.datetime(2026, 4, 1, tzinfo=dt.UTC)
        async with sharing(server) as session:
            response = await session.execute(
                ShareNotification.query(
                    filter=and_(
                        ShareNotification.after(since),
                        ShareNotification.before(until),
                        ShareNotification.object_type == "Mailbox",
                        ShareNotification.object_account_id == SHARED,
                    ),
                    sort=[Comparator("created", is_ascending=False)],
                ).then(lambda found: ShareNotification.get(found.ids))
            )
            _, got = response.expect_all()

        (query, asked), _ = calls(server)
        assert query == "ShareNotification/query"
        assert asked == {
            "accountId": ACCOUNT,
            "filter": {
                "operator": "AND",
                "conditions": [
                    {"after": "2026-03-01T00:00:00Z"},
                    {"before": "2026-04-01T00:00:00Z"},
                    {"objectType": "Mailbox"},
                    {"objectAccountId": SHARED},
                ],
            },
            "sort": [{"property": "created", "isAscending": False}],
        }

        given, taken = got.list
        assert given.id == "n1"
        assert given.created == dt.datetime(2026, 3, 1, 12, tzinfo=dt.UTC)
        by = given.changed_by
        assert isinstance(by, Entity)
        assert (by.name, by.email, by.principal_id) == (
            "Joe Bloggs",
            "joe.bloggs@example.com",
            "p2",
        )
        assert (given.object_type, given.object_account_id, given.object_id) == (
            "Mailbox",
            SHARED,
            "m7",
        )
        assert (given.old_rights, given.new_rights) == (
            None,
            {"mayRead": True, "mayWrite": False},
        )
        assert given.name == "Leads"
        # Of the server's own doing, and of rights that are no more.
        assert (taken.changed_by.email, taken.changed_by.principal_id) == (None, None)
        assert (taken.old_rights, taken.new_rights) == ({"mayRead": True}, None)

    asyncio.run(scenario())


def test_a_share_notification_can_only_be_destroyed() -> None:
    async def scenario() -> None:
        server = sharing_server()
        server.share_notifications = {"n1": dict(SHARED_WITH_JANE)}
        async with sharing(server) as session:
            response = await session.execute(ShareNotification.set(["n1", "n9"]))
            result = response.expect_first()

        assert calls(server) == [
            ("ShareNotification/set", {"accountId": ACCOUNT, "destroy": ["n1", "n9"]})
        ]
        assert result.destroyed == ["n1"]
        assert (result.not_destroyed or {})["n9"].type == "notFound"
        assert server.share_notifications == {}

        # Only if nothing else changed them, and in another account than the default.
        [call] = ShareNotification.set(["n2"], if_in_state="4", account_id=SHARED).calls
        assert call.args == {"accountId": SHARED, "ifInState": "4", "destroy": ["n2"]}

    asyncio.run(scenario())


def test_a_server_without_the_extension_is_asked_nothing_of_it() -> None:
    async def scenario() -> None:
        server = FakeJMAPServer()
        async with sharing(server) as session:
            with pytest.raises(CapabilityNotSupportedError) as refused:
                _ = await session.execute(Principal.get())

        assert refused.value.capability == PRINCIPALS_URN
        assert server.api_requests == []

    asyncio.run(scenario())


def test_principals_are_kept_in_a_repository_and_a_store_with_their_accounts() -> None:
    async def scenario() -> None:
        server = sharing_server()
        store = FakeKV()
        async with sharing(server) as session:
            principals = await session.add_repo(
                Principal, cache=KVCache(store, Principal, "app:a1:Principal")
            )

            assert principals.account_id == ACCOUNT
            assert [p.name for p in await principals.get_all()] == [
                "Jane Doe",
                "Joe Bloggs",
                "Sales",
            ]

        # As the next session finds them, the accounts of each among them.
        later = KVCache(store, Principal, "app:a1:Principal")
        sales = await later.get("p3")
        assert sales is not None
        assert sales.accounts == {SHARED: Account.model_validate(SHARED_ACCOUNT)}
        joe = await later.get("p2")
        assert joe is not None
        assert joe.accounts is None

    asyncio.run(scenario())
