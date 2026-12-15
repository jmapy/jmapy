# Copyright (c) 2026 Nathan Zilora
# SPDX-License-Identifier: MIT

"""
The blob management extension of JMAP (RFC 9404): urn:ietf:params:jmap:blob.

It gives the Blob data type, whose Blob/copy is core's (RFC 8620, section 6.3),
three more methods: Blob/upload makes blobs from data in the request, Blob/get
reads them, and Blob/lookup finds the objects that refer to them. Start the
session with BlobCapability to call them. The server must support the extension,
and so must the account they are called in.
"""

import base64
import binascii
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any, ClassVar, cast, override

from pydantic import BaseModel
from pydantic.alias_generators import to_camel

from jmapy.capability.base import CapabilityType
from jmapy.capability.blob.blob import (
    BLOB_URN,
    Blob,
    BlobGetResponse,
    BlobInfo,
    BlobLookupResponse,
    BlobUploadResponse,
    CreatedBlob,
    DataSource,
    UploadObject,
)
from jmapy.errors import JMAPYLimitError
from jmapy.orm.base import AnyChain, DataType

if TYPE_CHECKING:
    from jmapy.session import JMAPSession

__all__ = (
    "BLOB_URN",
    "Blob",
    "BlobAccountSettings",
    "BlobCapability",
    "BlobGetResponse",
    "BlobInfo",
    "BlobLookupResponse",
    "BlobSessionSettings",
    "BlobUploadResponse",
    "CreatedBlob",
    "DataSource",
    "UploadObject",
)


class BlobSessionSettings(BaseModel):
    """The extension's settings for the session: there are none (RFC 9404, 3.1)."""


class BlobAccountSettings(BaseModel):
    """What an account allows of the extension (RFC 9404, section 3.1)."""

    max_size_blob_set: int | None
    """The most bytes a blob Blob/upload makes may have; None for the server's say."""
    max_data_sources: int
    """The most parts one blob of a Blob/upload may join."""
    supported_type_names: list[str]
    """The types Blob/lookup can look in."""
    supported_digest_algorithms: list[str]
    """The algorithms Blob/get can give digests by, the preferred first."""

    model_config = {"alias_generator": to_camel}  # pyright: ignore[reportUnannotatedClassAttribute]


def _size(sources: list[dict[str, Any]]) -> int | None:
    """Count the bytes that the data sources `sources` join, or None if unknown."""
    size = 0
    for source in sources:
        text, encoded = source.get("data:asText"), source.get("data:asBase64")
        length = cast("object", source.get("length"))
        if isinstance(text, str):
            size += len(text.encode())
        elif isinstance(encoded, str):
            try:
                size += len(base64.b64decode(encoded, validate=True))
            except binascii.Error:
                # The server refuses it, as it must.
                return None
        elif isinstance(length, int):
            size += length
        else:
            # A blob's to its end, which isn't known here.
            return None
    return size


class BlobCapability[S: JMAPSession](
    CapabilityType[S, BlobSessionSettings, BlobAccountSettings]
):
    URN: ClassVar[str] = BLOB_URN
    SessionInformation: ClassVar[type[BaseModel]] = BlobSessionSettings
    AccountInformation: ClassVar[type[BaseModel]] = BlobAccountSettings
    # None: Blob is core's, and the calls of this capability name it themselves.
    DATA_TYPES: ClassVar[Sequence[type[DataType]]] = ()  # pyright: ignore[reportIncompatibleVariableOverride]

    def __init__(self, session: S) -> None:  # pyright: ignore[reportMissingSuperCall]
        self.session: S = session

    @override
    @asynccontextmanager
    async def lifespan(self) -> AsyncGenerator[None]:
        yield

    @override
    def check_request(self, methods: AnyChain) -> None:
        """
        Raise for a call of the extension in an account without it, or over its limits.

        CapabilityNotSupportedError for an account without the extension.
        JMAPYLimitError for a blob that Blob/upload would make of more parts
        than the account's maxDataSources, or of more bytes than its
        maxSizeBlobSet, which clients must not ask for (RFC 9404, section 3.1).
        The bytes of a range of a blob without a length can't be counted, so the
        size of a blob with one is left to the server, as are calls in an account
        given by reference.
        """
        for call in methods.calls:
            account = cast("object", call.args.get("accountId"))
            if call.capability != self.URN or not isinstance(account, str):
                continue
            settings = self.account_settings(account)
            create = cast("object", call.args.get("create"))
            if call.method_name != "Blob/upload" or not isinstance(create, dict):
                continue
            for creation_id, upload in cast(
                "dict[str, dict[str, Any]]", create
            ).items():
                sources = cast("list[dict[str, Any]]", upload.get("data") or [])
                JMAPYLimitError.check(
                    "maxDataSources",
                    settings.max_data_sources,
                    len(sources),
                    f"The number of parts of blob {creation_id}",
                )
                size = _size(sources)
                if settings.max_size_blob_set is not None and size is not None:
                    JMAPYLimitError.check(
                        "maxSizeBlobSet",
                        settings.max_size_blob_set,
                        size,
                        f"The size in bytes of blob {creation_id}",
                    )
