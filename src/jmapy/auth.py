# Copyright (c) 2026 Nathan Zilora
# SPDX-License-Identifier: MIT

from typing import Protocol, override

from aiohttp import (
    ClientHandlerType,
    ClientRequest,
    ClientResponse,
    encode_basic_auth,
)
from aiohttp.client_middlewares import ClientMiddlewareType
from attr import dataclass


class AccountAuthProtocol(Protocol):
    middleware: ClientMiddlewareType

    @property
    def domain(self) -> str | None: ...


@dataclass(frozen=True, slots=True)
class BasicLogin(AccountAuthProtocol):
    email: str
    password: str

    @override
    async def middleware(
        self,
        request: ClientRequest,
        handler: ClientHandlerType,
    ) -> ClientResponse:
        request.headers["Authorization"] = encode_basic_auth(self.email, self.password)
        return await handler(request)

    @property
    @override
    def domain(self) -> str:
        return self.email.split("@")[-1]


@dataclass(frozen=True)
class BearerLogin(AccountAuthProtocol):
    token: str

    @override
    async def middleware(
        self,
        request: ClientRequest,
        handler: ClientHandlerType,
    ) -> ClientResponse:
        request.headers["Authorization"] = f"Bearer {self.token}"
        return await handler(request)

    @property
    @override
    def domain(self) -> None:
        return None
