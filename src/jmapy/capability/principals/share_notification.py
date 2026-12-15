# Copyright (c) 2026 Nathan Zilora
# SPDX-License-Identifier: MIT

"""The ShareNotification data type (RFC 9670, section 3)."""

import datetime as dt
from collections.abc import Iterable
from typing import Any, Self, override

from jmapy.models import ID, UTCDate
from jmapy.orm.base import (
    DEFAULT,
    DEFAULT_ACCOUNT,
    DataType,
    ListReference,
    MethodChain,
    NullDictReference,
    NullReference,
    Reference,
)
from jmapy.orm.filtering import FilterCondition
from jmapy.orm.query import QueryableData
from jmapy.orm.query_changes import QueryChangableData
from jmapy.orm.set import SetResponse, SettableData
from jmapy.repository import CachableDataType


class Entity(DataType):
    """Who changed what the user may do with a shared object."""

    name: Reference[Self, str] = Reference(str)
    email: NullReference[Self, str] = NullReference(str, default=None)
    principal_id: NullReference[Self, ID] = NullReference(ID, default=None)
    """The id of their Principal, if they have one."""


class ShareNotification(  # pyright: ignore[reportUnsafeMultipleInheritance]
    CachableDataType, QueryableData, QueryChangableData, SettableData, DataType
):
    """
    A record that what the user may do with a shared object changed.

    The server makes them, in the account the Principals are in, and a program
    can only destroy them, as when the user dismisses one (RFC 9670, section 3).
    """

    id: Reference[Self, ID] = Reference(ID, init=False)  # pyright: ignore[reportIncompatibleVariableOverride]
    created: Reference[Self, UTCDate] = Reference(UTCDate, init=False)
    changed_by: Reference[Self, Entity] = Reference(Entity, init=False)
    object_type: Reference[Self, str] = Reference(str, init=False)
    """The name of the object's data type, such as "Mailbox"."""
    object_account_id: Reference[Self, ID] = Reference(ID, init=False)
    object_id: Reference[Self, ID] = Reference(ID, init=False)
    old_rights: NullDictReference[Self, str, bool] = NullDictReference(
        str, bool, init=False
    )
    """The object's myRights for the user before the change."""
    new_rights: NullDictReference[Self, str, bool] = NullDictReference(
        str, bool, init=False
    )
    """The object's myRights for the user after the change."""
    name: Reference[Self, str] = Reference(str, init=False)
    """
    The object's name when the notification was made, to tell a user who can
    reach the object no more what it was.
    """

    @override
    @classmethod
    def set(  # pyright: ignore[reportIncompatibleMethodOverride]
        cls,
        destroy: Iterable[ID] | ListReference[Any, ID],
        if_in_state: str | Reference[Any, str] | None = None,
        account_id: ID | Reference[Any, ID] | DEFAULT_ACCOUNT = DEFAULT,
    ) -> MethodChain[SetResponse[Self]]:
        """
        Destroy the notifications with the ids `destroy`, as dismissing them does.

        That is all a /set of them can do: the server refuses to create or update
        one, as forbidden (RFC 9670, section 3.3).
        """
        return super().set(
            if_in_state=if_in_state, destroy=destroy, account_id=account_id
        )

    @classmethod
    def after(cls, moment: dt.datetime) -> FilterCondition:
        """Match the notifications made at `moment` or later."""
        return FilterCondition("after", moment)

    @classmethod
    def before(cls, moment: dt.datetime) -> FilterCondition:
        """Match the notifications made before `moment`."""
        return FilterCondition("before", moment)
