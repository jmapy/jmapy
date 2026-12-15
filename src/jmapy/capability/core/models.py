# Copyright (c) 2026 Nathan Zilora
# SPDX-License-Identifier: MIT

from pydantic import BaseModel
from pydantic.alias_generators import to_camel

from jmapy.errors import (
    AUTHENTICATION_STATUSES,
    JMAPYAuthenticationError,
    JMAPYRequestError,
)
from jmapy.models import ID


class CoreSessionSettings(BaseModel):
    """The server's limits and collations (RFC 8620, section 2)."""

    max_size_upload: int
    max_concurrent_upload: int
    max_size_request: int
    max_concurrent_requests: int
    max_calls_in_request: int
    max_objects_in_get: int
    max_objects_in_set: int
    collation_algorithms: list[str]

    model_config = {"alias_generator": to_camel}  # pyright: ignore[reportUnannotatedClassAttribute]


class CoreAccountSettings(BaseModel): ...


class UploadResponse(BaseModel):
    account_id: ID
    blob_id: ID | None = None
    type: str
    size: int

    model_config = {"alias_generator": to_camel}  # pyright: ignore[reportUnannotatedClassAttribute]


class ProblemDetails(BaseModel):
    """
    What a server sends with a request-level error (RFC 8620, section 3.6.1).

    It is an RFC 7807 problem details object; only the members JMAP uses are kept.
    """

    type: str | None = None
    status: int | None = None
    """The HTTP status, which a WebSocket's RequestError has to give."""
    detail: str | None = None
    limit: str | None = None

    def error(self, url: str, status: int) -> JMAPYRequestError:
        """Return what a request to `url` refused with this and `status` raises."""
        error = (
            JMAPYAuthenticationError
            if status in AUTHENTICATION_STATUSES
            else JMAPYRequestError
        )
        return error(url, status, self.type, self.detail, self.limit)
