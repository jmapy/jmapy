# Copyright (c) 2026 Nathan Zilora
# SPDX-License-Identifier: MIT

from typing import (
    TYPE_CHECKING,
    Any,
    Literal,
    NamedTuple,
    Never,
    NotRequired,
    TypedDict,
)

from aiohttp import ClientConnectionError

if TYPE_CHECKING:
    from jmapy.capability.base import CapabilityType


class JMAPYError(Exception): ...


class JMAPYMethodError(JMAPYError):
    def __init__(
        self, type_: str, call_id: str, description: str | None = None
    ) -> None:
        self.type: str = type_
        self.call_id: str = call_id
        self.description: str | None = description
        self.msg: str = f"Error during method call '{self.call_id}': {self.type}."
        if self.description:
            self.msg += (
                f" The following information was included: '{self.description}'."
            )
        super().__init__(self.msg)


class MethodError[T](NamedTuple):
    error: Literal["error"]
    details: T
    call_id: str

    def raise_on_error(self) -> Never:
        raise JMAPYMethodError(
            self.details["type"],  # pyright: ignore[reportIndexIssue, reportUnknownArgumentType]
            self.call_id,
            self.details.get("description"),  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType, reportAttributeAccessIssue]
        )

    def is_error(self) -> Literal[True]:
        return True


class ServerUnavailable(TypedDict):
    type: Literal["serverUnavailable"]


class ServerFail(TypedDict):
    type: Literal["serverFail"]
    description: str


class ServerPartialFail(TypedDict):
    type: Literal["serverPartialFail"]


class UnknownMethod(TypedDict):
    type: Literal["unknownMethod"]


class InvalidArguments(TypedDict):
    type: Literal["invalidArguments"]
    description: NotRequired[str]


class InvalidResultReference(TypedDict):
    type: Literal["invalidResultReference"]


class Forbidden(TypedDict):
    type: Literal["forbidden"]


class AccountNotFound(TypedDict):
    type: Literal["accountNotFound"]


class AccountNotSupportedByMethod(TypedDict):
    type: Literal["accountNotSupportedByMethod"]


class AccountReadOnly(TypedDict):
    type: Literal["accountReadOnly"]


type GenericFailure = MethodError[
    ServerUnavailable
    | ServerFail
    | ServerPartialFail
    | UnknownMethod
    | InvalidArguments
    | InvalidResultReference
    | Forbidden
    | AccountNotFound
    | AccountNotSupportedByMethod
    | AccountReadOnly
]


class RequestTooLarge(TypedDict):
    type: Literal["requestTooLarge"]


type GetFailure = MethodError[RequestTooLarge]


class CannotCalculateChanges(TypedDict):
    type: Literal["cannotCalculateChanges"]


type ChangesFailure = MethodError[CannotCalculateChanges]


class StateMismatch(TypedDict):
    type: Literal["stateMismatch"]


type SetFailure = MethodError[RequestTooLarge | StateMismatch]

type PushSetFailure = MethodError[RequestTooLarge]
"""A PushSubscription/set takes no ifInState, so it has no state to mismatch."""


class FromAccountNotValid(TypedDict):
    type: Literal["fromAccountNotFound"]


class FromAccountNotSupportedByMethod(TypedDict):
    type: Literal["fromAccountNotSupportedByMethod"]


type CopyFailure = MethodError[
    FromAccountNotValid | FromAccountNotSupportedByMethod | StateMismatch
]


class AnchorNotFound(TypedDict):
    type: Literal["anchorNotFound"]


class UnsupportedSort(TypedDict):
    type: Literal["unsupportedSort"]


class UnsupportedFilter(TypedDict):
    type: Literal["unsupportedFilter"]


type QueryFailure = MethodError[AnchorNotFound | UnsupportedSort | UnsupportedFilter]


class TooManyChanges(TypedDict):
    type: Literal["tooManyChanges"]


type QueryChangesFailure = MethodError[TooManyChanges | CannotCalculateChanges]


class UnknownDataType(TypedDict):
    type: Literal["unknownDataType"]


type BlobLookupFailure = MethodError[UnknownDataType]
"""
A Blob/lookup of a type the server can't look blobs up in, or whose capability
the request doesn't use (RFC 9404, section 4.3).
"""


class CapabilityNotSupportedError(JMAPYError):
    capability: str
    account: str | None
    """The account without the capability, when it was asked of one."""
    msg: str

    def __init__(
        self,
        capability: "CapabilityType[Any, Any, Any] | str",
        account: str | None = None,
    ) -> None:
        self.capability = capability if isinstance(capability, str) else capability.URN
        self.account = account
        self.msg = (
            f"The server does not support the capability {self.capability}"
            if account is None
            else (
                f"The account {account} does not support the capability "
                f"{self.capability}"
            )
        )

        super().__init__(self.msg)


class JMAPYLimitError(JMAPYError, ValueError):
    """
    A request goes over one of the server's limits, so it was not sent.

    The limit is named as the session resource names it, and as a server's limit
    problem would (RFC 8620, sections 2 and 3.6.1): maxCallsInRequest,
    maxObjectsInSet, maxSizeRequest or maxSizeUpload. Make the request smaller, or
    split it into several.
    """

    def __init__(self, limit: str, maximum: int, size: int, what: str) -> None:
        self.limit: str = limit
        self.maximum: int = maximum
        """The server's limit."""
        self.size: int = size
        """What the request came to: over the limit."""
        self.msg: str = f"{what} is {size}, over the server's {limit} of {maximum}"
        super().__init__(self.msg)

    @classmethod
    def check(cls, limit: str, maximum: int, size: int, what: str) -> None:
        """Raise one if `size` is over `maximum`, the server's `limit`."""
        if size > maximum:
            raise cls(limit, maximum, size, what)


class JMAPYRequestError(JMAPYError):
    """
    The server answered an HTTP request with an error status.

    For a request-level error (RFC 8620, section 3.6.1) it sends a problem details
    object, whose type, detail and limit are kept.
    """

    def __init__(
        self,
        url: str,
        status: int,
        type_: str | None = None,
        detail: str | None = None,
        limit: str | None = None,
    ) -> None:
        self.url: str = url
        self.status: int = status
        self.type: str | None = type_
        """The problem's URN, such as urn:ietf:params:jmap:error:limit."""
        self.detail: str | None = detail
        self.limit: str | None = limit
        """The limit a request went over, for the limit problem."""
        self.msg: str = f"{url} answered with HTTP {status}"
        if type_:
            self.msg += f" ({type_})"
        if detail:
            self.msg += f": {detail}"
        super().__init__(self.msg)


class JMAPYAuthenticationError(JMAPYRequestError):
    """The server refused the login: it answered with HTTP 401 or 403."""


class JMAPYResponseError(JMAPYError):
    """The server answered, but not with what JMAP says it should."""


class JMAPYOAuthError(JMAPYError):
    """
    An authorization server refused a request, with an OAuth error.

    `error` is the error's code (RFC 6749, section 5.2), such as invalid_grant for
    a refresh token that works no more, or access_denied for a user who said no;
    `description` and `uri` are what the server added to it, if anything.
    """

    def __init__(
        self, error: str, description: str | None = None, uri: str | None = None
    ) -> None:
        self.error: str = error
        self.description: str | None = description
        self.uri: str | None = uri
        self.msg: str = f"The authorization server refused the request: {error}"
        if description:
            self.msg += f" ({description})"
        super().__init__(self.msg)


class JMAPYConnectionError(JMAPYError, ClientConnectionError):
    """
    The connection a request went over closed before the server answered it.

    The server may have carried the request out or not, so it isn't sent again:
    a request that changes nothing can be. It is aiohttp's ClientConnectionError
    too, as a request over HTTP that loses its connection raises.
    """


AUTHENTICATION_STATUSES = frozenset({401, 403})


class JMAPYSessionError(JMAPYError, ValueError):
    """
    No server returned a session resource, so there is no session to start.

    It is a ValueError as well, which start_session raised for this before.
    """

    def __init__(self, attempts: list[tuple[str, int | Exception]]) -> None:
        self.attempts: list[tuple[str, int | Exception]] = attempts
        """Each URL asked, with the HTTP status it answered or the error it raised."""
        tried = "; ".join(f"{url} gave {result!r}" for url, result in attempts)
        self.msg: str = (
            "No JMAP Session APIs returned a successful response. "
            f"Unable to configure session. Tried {tried}."
        )
        super().__init__(self.msg)

    @property
    def login_refused(self) -> bool:
        """Whether a server refused the login (HTTP 401 or 403)."""
        return any(
            isinstance(result, int) and result in AUTHENTICATION_STATUSES
            for _, result in self.attempts
        )


class JMAPYCacheFullError(JMAPYError):
    """A repository's cache can't hold every object it was given."""


class JMAPYPaginationError(JMAPYError):
    """
    The results of a /query kept changing while its pages were fetched.

    A change moves the results, so that a page asked for after it may pass some
    over. Response.paginate goes through the query again when it finds one: this
    says that each of its `retries` tries found another. `method` is the query's.
    """

    def __init__(self, method: str, retries: int) -> None:
        self.method: str = method
        self.retries: int = retries
        again = (
            f", and during each of the {retries} tries to go through them again"
            if retries
            else ""
        )
        super().__init__(
            f"The results of {method} changed while they were paged through{again}."
        )


class JMAPYPushError(JMAPYError):
    """
    A push to a push subscription that can't be read, or can't be verified.

    It can't be read when it isn't encrypted to the subscription's keys, was changed
    on the way, or is neither a StateChange nor a PushVerification. It can't be
    verified when the server refuses its code for the subscription it names.
    """
