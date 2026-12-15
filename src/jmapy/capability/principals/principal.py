# Copyright (c) 2026 Nathan Zilora
# SPDX-License-Identifier: MIT

"""The Principal data type (RFC 9670, section 2)."""

from typing import Any, Self

from jmapy.models import ID, Account
from jmapy.orm.base import (
    DataType,
    NullDictReference,
    NullReference,
    Reference,
)
from jmapy.orm.filtering import FilterCondition
from jmapy.orm.query import QueryableData
from jmapy.orm.query_changes import QueryChangableData
from jmapy.orm.set import SettableData
from jmapy.repository import CachableDataType


class Principal(  # pyright: ignore[reportUnsafeMultipleInheritance]
    CachableDataType, QueryableData, QueryChangableData, SettableData, DataType
):
    """
    Someone or something that data can be shared with (RFC 9670, section 2).

    It is a person, a group, a resource such as a projector, or a location. The
    server decides which changes a /set may make, and refuses the rest as
    forbidden: often only the `name`, `description` and `time_zone` of the user's
    own Principal (see PrincipalsAccountSettings.current_user_principal_id). A
    server that reads its Principals from a directory may answer /changes and
    /queryChanges with cannotCalculateChanges.

    A server may say less of one than the RFC has it say: Stalwart gives no
    `time_zone`, `capabilities` or `accounts`, which then read as None.
    """

    id: Reference[Self, ID] = Reference(ID, init=False)  # pyright: ignore[reportIncompatibleVariableOverride]
    type: Reference[Self, str] = Reference(str)
    """One of "individual", "group", "resource", "location" and "other"."""
    name: Reference[Self, str] = Reference(str)
    description: NullReference[Self, str] = NullReference(str, default=None)
    email: NullReference[Self, str] = NullReference(str, default=None)
    time_zone: NullReference[Self, str] = NullReference(str, default=None)
    """Its time zone, by its name in the IANA Time Zone Database, if known."""
    capabilities: NullDictReference[Self, str, dict[str, Any]] = NullDictReference(
        str, dict[str, Any], init=False
    )
    """
    What each capability says of the Principal, by the capability's URI. None from
    a server that leaves it out, though the RFC has every Principal give it.
    """
    accounts: NullDictReference[Self, ID, Account] = NullDictReference(
        ID, Account, init=False
    )
    """
    The accounts with data of the Principal that the user may reach, by id.

    They include those the session doesn't list, which are the ones the user is
    subscribed to nothing in (RFC 9670, section 1.4).
    """

    @classmethod
    def name_contains(cls, text: str) -> FilterCondition:
        """Match the Principals whose name has `text` in it."""
        return FilterCondition("name", text)

    @classmethod
    def email_contains(cls, text: str) -> FilterCondition:
        """Match the Principals whose email address has `text` in it."""
        return FilterCondition("email", text)

    @classmethod
    def text_contains(cls, text: str) -> FilterCondition:
        """Match the Principals whose name, email or description has `text` in it."""
        return FilterCondition("text", text)

    @classmethod
    def has_account(cls, *account_ids: ID) -> FilterCondition:
        """Match the Principals that any of the accounts `account_ids` belong to."""
        return FilterCondition("accountIds", list(account_ids))
