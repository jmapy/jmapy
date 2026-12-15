# Copyright (c) 2026 Nathan Zilora
# SPDX-License-Identifier: MIT

from collections.abc import Sequence
from contextlib import AbstractAsyncContextManager
from typing import TYPE_CHECKING, ClassVar, Protocol

from pydantic import BaseModel

from jmapy.orm.base import AnyChain, DataType

if TYPE_CHECKING:
    from jmapy.session import JMAPSession


class CapabilityType[S: JMAPSession, B: BaseModel, A: BaseModel](Protocol):
    URN: ClassVar[str]
    DATA_TYPES: Sequence[type[DataType]]
    SessionInformation: ClassVar[type[BaseModel]]
    AccountInformation: ClassVar[type[BaseModel]]

    session: S

    def __init__(
        self,
        session: S,
    ) -> None: ...

    @property
    def settings(self) -> B:
        return self.session.setting(self.URN, self.SessionInformation)  # pyright: ignore[reportReturnType]

    def account_settings(self, account: str) -> A:
        return self.session.setting(self.URN, self.AccountInformation, account)  # pyright: ignore[reportReturnType]

    def lifespan(self) -> AbstractAsyncContextManager[None]: ...

    def check_request(self, methods: AnyChain) -> None:
        """
        Raise if the server would refuse `methods` for this capability's sake.

        Before sending a request, the session asks each capability the request
        uses (those in its `using`), in the order of their URNs, once the calls'
        default accounts are filled in. So a request the server would refuse,
        such as one over a limit of the capability, isn't sent. Nothing is
        refused unless a capability says so.
        """
        _ = methods
