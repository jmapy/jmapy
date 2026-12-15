# Copyright (c) 2026 Nathan Zilora
# SPDX-License-Identifier: MIT

"""
The sharing extension of JMAP (RFC 9670): urn:ietf:params:jmap:principals.

It has two data types. A Principal is someone or something that data can be shared
with, and a ShareNotification records that what the user may do with a shared
object changed. Start the session with PrincipalsCapability to call their methods.

A data type that can be shared has three properties for it (RFC 9670, section 4):
isSubscribed, myRights, and shareWith, which gives the rights of each Principal
it is shared with by the Principal's id. Sharing an object is a patch of its
shareWith, `Type.share_with[principal_id]`.
"""

from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, ClassVar, override

from pydantic import BaseModel
from pydantic.alias_generators import to_camel

from jmapy.capability.base import CapabilityType
from jmapy.capability.principals.principal import Principal
from jmapy.capability.principals.share_notification import Entity, ShareNotification
from jmapy.models import ID
from jmapy.orm.base import DataType

if TYPE_CHECKING:
    from jmapy.session import JMAPSession

__all__ = (
    "PRINCIPALS_OWNER_URN",
    "PRINCIPALS_URN",
    "Entity",
    "Principal",
    "PrincipalsAccountSettings",
    "PrincipalsCapability",
    "PrincipalsOwner",
    "PrincipalsSessionSettings",
    "ShareNotification",
)

PRINCIPALS_URN = "urn:ietf:params:jmap:principals"
"""The URI of the sharing extension (RFC 9670)."""
PRINCIPALS_OWNER_URN = "urn:ietf:params:jmap:principals:owner"
"""
The URI an account names its owner under (RFC 9670, section 1.5.2). Only accounts
have it: a request never uses it, and the session's capabilities never name it.
"""


class PrincipalsSessionSettings(BaseModel):
    """The extension's settings for the session: there are none (RFC 9670, 1.5.1)."""


class PrincipalsAccountSettings(BaseModel):
    """What an account with Principals says of the user (RFC 9670, section 1.5.1)."""

    current_user_principal_id: ID | None
    """The id of the user's own Principal in the account, if it has one there."""

    model_config = {"alias_generator": to_camel}  # pyright: ignore[reportUnannotatedClassAttribute]


class PrincipalsOwner(BaseModel):
    """The Principal an account belongs to (RFC 9670, section 1.5.2)."""

    account_id_for_principal: ID
    """The id of the account that the Principal is in."""
    principal_id: ID

    model_config = {"alias_generator": to_camel}  # pyright: ignore[reportUnannotatedClassAttribute]


class PrincipalsCapability[S: JMAPSession](
    CapabilityType[S, PrincipalsSessionSettings, PrincipalsAccountSettings]
):
    URN: ClassVar[str] = PRINCIPALS_URN
    SessionInformation: ClassVar[type[BaseModel]] = PrincipalsSessionSettings
    AccountInformation: ClassVar[type[BaseModel]] = PrincipalsAccountSettings
    DATA_TYPES: ClassVar[Sequence[type[DataType]]] = (Principal, ShareNotification)  # pyright: ignore[reportIncompatibleVariableOverride]

    def __init__(self, session: S) -> None:  # pyright: ignore[reportMissingSuperCall]
        self.session: S = session

    @override
    @asynccontextmanager
    async def lifespan(self) -> AsyncGenerator[None]:
        yield

    def owner(self, account: ID) -> PrincipalsOwner | None:
        """
        Return the Principal that `account` belongs to, and the account it is in.

        None if the account belongs to none, as the account the Principals
        themselves are in may, or if the session doesn't list the account: what
        such an account has is in the `accounts` of the Principal it belongs to.
        """
        listed = self.session.accounts.get(account)
        if listed is None or PRINCIPALS_OWNER_URN not in listed.account_capabilities:
            return None
        return self.session.setting(PRINCIPALS_OWNER_URN, PrincipalsOwner, account)
