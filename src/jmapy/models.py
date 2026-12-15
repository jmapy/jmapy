# Copyright (c) 2026 Nathan Zilora
# SPDX-License-Identifier: MIT

from __future__ import annotations

import datetime as dt
import string
from typing import TYPE_CHECKING, Annotated, Any, NamedTuple

from pydantic import (
    AfterValidator,
    BaseModel,
    Field,
)
from pydantic.alias_generators import to_camel

if TYPE_CHECKING:
    from collections.abc import Callable

# RFC 8620, section 1.2; the hyphen last, so that a pattern reads it as itself.
ID_ALLOWED_CHARS = string.ascii_letters + string.digits + "_-"

# The pattern isn't anchored, so it lets any id through: a server echoes the
# creation ids a client chose, and clients choose ones outside the alphabet, such
# as domain names, which servers accept.
ID = Annotated[
    str,
    Field(min_length=1, max_length=255, pattern=f"[{ID_ALLOWED_CHARS}]*"),
]


Date = Annotated[dt.datetime, "Date"]
"""
A JMAP Date (RFC 8620, section 1.4): a moment, and the offset from UTC it was
given at, such as 2014-10-30T14:12:00+08:00.

A property of this type is sent with the offset its datetime has, as an Email's
sentAt keeps the sender's. Every other datetime is sent as a UTCDate.
"""

UTCDate = Annotated[dt.datetime, "UTCDate"]
"""
A JMAP UTCDate (RFC 8620, section 1.4): a moment in UTC, such as
2014-10-30T06:12:00Z.

A datetime of any offset is converted when sent, which is how one of the plain
type datetime is sent too.
"""


def check_and_return(condition: Callable[[str], bool]) -> Callable[..., str]:
    def check(string: str) -> str:
        if condition(string):
            return string
        msg = f"Condition failed when validating '{string}'"
        # pydantic turns a ValueError into its ValidationError, which can't be
        # raised with a message.
        raise ValueError(msg)

    return check


DownloadUrl = Annotated[
    str,
    AfterValidator(
        check_and_return(
            lambda string: all(
                f"{{{variable}}}" in string
                for variable in ("accountId", "blobId", "type", "name")
            )
        )
    ),
]
UploadUrl = Annotated[
    str,
    AfterValidator(
        check_and_return(
            lambda string: all(
                f"{{{variable}}}" in string for variable in ("accountId",)
            )
        )
    ),
]
EventSourceUrl = Annotated[
    str,
    AfterValidator(
        check_and_return(
            lambda string: all(
                f"{{{variable}}}" in string
                for variable in ("types", "closeafter", "ping")
            )
        )
    ),
]


class Account(BaseModel):
    name: str
    is_personal: bool
    is_read_only: bool
    account_capabilities: dict[str, Any]

    model_config = {"alias_generator": to_camel}  # pyright: ignore[reportUnannotatedClassAttribute]


class SessionResponse(BaseModel):
    capabilities: dict[str, Any]
    accounts: dict[ID, Account]
    primary_accounts: dict[str, ID]
    username: str
    api_url: str
    download_url: DownloadUrl
    upload_url: UploadUrl
    event_source_url: EventSourceUrl
    state: str

    model_config = {"alias_generator": to_camel}  # pyright: ignore[reportUnannotatedClassAttribute]


class Invocation(NamedTuple):
    name: str
    data: dict[str, Any]
    call_id: str


class JMAPResponse(BaseModel):
    method_responses: tuple[Invocation, ...]
    created_ids: dict[ID, ID] | None = None
    session_state: str

    model_config = {  # pyright: ignore[reportUnannotatedClassAttribute]
        "alias_generator": to_camel,
        "frozen": True,
    }
