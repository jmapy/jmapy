# Copyright (c) 2026 Nathan Zilora
# SPDX-License-Identifier: MIT

# pyright: reportUnannotatedClassAttribute=false
"""
The Blob data type (RFC 8620, section 6), with the blob extension's methods.

Blob/copy is core's. Blob/upload, Blob/get and Blob/lookup are the blob management
extension's (RFC 9404), which a session calls only if it was started with
BlobCapability, and the server and the account have the extension.
"""

import base64
from collections.abc import Iterable, Mapping
from typing import Any, Self, cast, override

from jmapy.models import ID
from jmapy.orm.base import (
    DEFAULT,
    DEFAULT_ACCOUNT,
    DataType,
    DictReference,
    ListReference,
    MethodCall,
    MethodChain,
    NullDictReference,
    NullListReference,
    NullReference,
    Reference,
    ReferenceBase,
    ResponseType,
    bind_arg,
)
from jmapy.orm.copy import BlobCopyResponse, CopyableData
from jmapy.orm.set import SetError

BLOB_URN = "urn:ietf:params:jmap:blob"
"""The URI of the blob management extension (RFC 9404)."""


class DataSource(DataType):
    """
    A part of a blob that Blob/upload makes (RFC 9404, section 4.1).

    It is text, bytes, or a range of another blob, as from_text, from_bytes and
    from_blob make it. A blob's parts are joined in order.
    """

    data_as_text: NullReference[Self, str] = NullReference[Self, str](
        str, attr_name="data:asText", default=None
    )
    data_as_base64: NullReference[Self, str] = NullReference[Self, str](
        str, attr_name="data:asBase64", default=None
    )
    blob_id: NullReference[Self, ID] = NullReference[Self, ID](ID, default=None)
    offset: NullReference[Self, int] = NullReference[Self, int](int, default=None)
    length: NullReference[Self, int] = NullReference[Self, int](int, default=None)

    @classmethod
    def from_text(cls, text: str) -> Self:
        """Make the part of the UTF-8 bytes of `text`."""
        return cls(data_as_text=text)

    @classmethod
    def from_bytes(cls, data: bytes) -> Self:
        """Make the part of the bytes `data`, which go to the server in base64."""
        return cls(data_as_base64=base64.b64encode(data).decode("ascii"))

    @classmethod
    def from_blob(
        cls, blob_id: ID, offset: int | None = None, length: int | None = None
    ) -> Self:
        """
        Make the part of the bytes of the blob `blob_id`, or `length` from `offset`.

        They are from the start, and to the end, unless given. "#k" names the blob
        that a Blob/upload made as `k` earlier in the request.
        """
        source = cls(blob_id=blob_id)
        # Left out unless given, rather than sent as null.
        if offset is not None:
            source.offset = offset
        if length is not None:
            source.length = length
        return source


class UploadObject(DataType):
    """A blob for Blob/upload to make: the parts of its `data`, and its type."""

    data: ListReference[Self, DataSource] = ListReference[Self, DataSource](DataSource)
    type: NullReference[Self, str] = NullReference[Self, str](str, default=None)


class CreatedBlob(ResponseType):
    """A blob that Blob/upload made: its id, size, and type, if the server knows it."""

    id = Reference[Self, ID](ID)
    type = NullReference[Self, str](str, default=None)
    size = Reference[Self, int](int)


class BlobUploadResponse(ResponseType):
    """The answer to a Blob/upload: as a /set's, with no state, as blobs have none."""

    account_id = Reference[Self, ID](ID)
    created = NullDictReference[Self, ID, CreatedBlob](ID, CreatedBlob, default=None)
    not_created = NullDictReference[Self, ID, SetError](ID, SetError, default=None)


def _type_name(data_type: str | type[DataType]) -> str:
    if isinstance(data_type, str):
        return data_type
    return cast("str", getattr(data_type, "__data_type_name__", data_type.__name__))


class Blob(CopyableData, DataType):  # pyright: ignore[reportUnsafeMultipleInheritance]
    """
    Binary data that objects refer to by its id (RFC 8620, section 6).

    Its properties are those that Blob/get gives, each only if asked for.
    """

    id: Reference[Self, ID] = Reference[Self, ID](ID, init=False)
    data_as_text: NullReference[Self, str] = NullReference[Self, str](
        str, attr_name="data:asText", default=None
    )
    """The bytes as text; None if not asked for, or not UTF-8 (is_encoding_problem)."""
    data_as_base64: NullReference[Self, str] = NullReference[Self, str](
        str, attr_name="data:asBase64", default=None
    )
    """The bytes in base64; None if not asked for."""
    size: Reference[Self, int] = Reference[Self, int](int, init=False)
    """The size of the whole blob in bytes, whatever range was asked for."""
    is_encoding_problem: NullReference[Self, bool] = NullReference[Self, bool](
        bool, default=None
    )
    """Whether the bytes asked for as text aren't UTF-8; None if left out."""
    is_truncated: NullReference[Self, bool] = NullReference[Self, bool](
        bool, default=None
    )
    """Whether the range asked for goes past the end; None if left out."""

    def content(self) -> bytes:
        """
        Return the bytes Blob/get gave, from data:asBase64 or else data:asText.

        TypeError if it gave neither: they weren't asked for, or the text wasn't
        UTF-8 (ask for "data" to have it give base64 then).
        """
        if self.data_as_base64 is not None:
            return base64.b64decode(self.data_as_base64)
        if self.data_as_text is not None:
            return self.data_as_text.encode()
        msg = (
            "Blob/get gave no data: ask for it with the property 'data', which "
            "gives base64 for bytes that aren't UTF-8"
        )
        raise TypeError(msg)

    def digest(self, algorithm: str) -> str | None:
        """Return the base64 digest by `algorithm` that Blob/get gave, if any."""
        value = cast("object", self.__dict__.get(f"digest:{algorithm}"))
        return value if isinstance(value, str) else None

    @override
    @classmethod
    def copy(  # pyright: ignore[reportIncompatibleMethodOverride]
        cls,
        from_account_id: ID | Reference[Any, ID],
        account_id: ID | Reference[Any, ID],
        blob_ids: list[ID] | ListReference[Any, ID],
    ) -> MethodChain[BlobCopyResponse]:
        """Copy the blobs `blob_ids` from `from_account_id` to `account_id`."""
        return MethodChain(
            [
                MethodCall(
                    "Blob/copy",
                    {
                        **bind_arg("fromAccountId", from_account_id),
                        **bind_arg("accountId", account_id),
                        **bind_arg("blobIds", blob_ids),
                    },
                    cls.__new_call_id__(),
                    BlobCopyResponse,
                    None,
                )
            ]
        )

    @classmethod
    def upload(
        cls,
        create: Mapping[ID, UploadObject],
        account_id: ID | Reference[Any, ID] | DEFAULT_ACCOUNT = DEFAULT,
    ) -> "MethodChain[BlobUploadResponse]":
        """
        Make the blobs `create`, by creation id, from data in the request.

        This saves the round trip of an upload, for small blobs: RFC 9404 advises
        session.upload for those over a megabyte. A later call of the request
        names each blob made as "#" and its creation id, as does a later request
        given the response's created_ids.
        """
        return cls._call(
            "Blob/upload",
            {**bind_arg("accountId", account_id), **bind_arg("create", create)},
            BlobUploadResponse,
        )

    @classmethod
    def get(  # the arguments of RFC 9404's Blob/get
        cls,
        ids: Iterable[ID] | ReferenceBase[Any, list[ID]],
        properties: Iterable[str | ReferenceBase[Self, Any]] | None = None,
        account_id: ID | Reference[Any, ID] | DEFAULT_ACCOUNT = DEFAULT,
        *,
        digests: Iterable[str] = (),
        offset: int | None = None,
        length: int | None = None,
    ) -> "MethodChain[BlobGetResponse]":
        """
        Read the blobs `ids`, or `length` bytes of each from `offset`.

        `properties` are those to give: "data" (the bytes as text if they are
        UTF-8, or else in base64), Blob.data_as_text, Blob.data_as_base64 and
        Blob.size; the server gives "data" and size unless told. `digests` are
        algorithms of the account's supportedDigestAlgorithms to give a digest of
        the bytes by, which Blob.digest reads.
        """
        names = None
        if properties is not None or digests:
            asked = ["data", "size"] if properties is None else properties
            names = [p if isinstance(p, str) else p.attr_name for p in asked]
            names += [f"digest:{algorithm}" for algorithm in digests]
        return cls._call(
            "Blob/get",
            {
                **bind_arg("accountId", account_id),
                **bind_arg("ids", ids),
                **bind_arg("properties", names),
                **bind_arg("offset", offset),
                **bind_arg("length", length),
            },
            BlobGetResponse,
        )

    @classmethod
    def lookup(
        cls,
        ids: Iterable[ID] | ReferenceBase[Any, list[ID]],
        type_names: Iterable[str | type[DataType]],
        account_id: ID | Reference[Any, ID] | DEFAULT_ACCOUNT = DEFAULT,
    ) -> "MethodChain[BlobLookupResponse]":
        """
        Find the objects of `type_names` that refer to each of the blobs `ids`.

        Types are names or data types. The session must have the capability of
        each, which the request uses too (RFC 9404, section 4.3); the account's
        supportedTypeNames are those the server can look in.
        """
        names = tuple(_type_name(t) for t in type_names)
        return cls._call(
            "Blob/lookup",
            {
                **bind_arg("accountId", account_id),
                **bind_arg("typeNames", names),
                **bind_arg("ids", ids),
            },
            BlobLookupResponse,
            names,
        )

    @classmethod
    def _call[R](
        cls,
        method_name: str,
        args: dict[str, Any],
        resp_cls: type[R],
        refers_to: tuple[str, ...] = (),
    ) -> MethodChain[R]:
        """Make a call of `method_name`: of this capability, not core's."""
        return MethodChain[R](
            [
                MethodCall(
                    method_name,
                    args,
                    cls.__new_call_id__(),
                    resp_cls,
                    None,
                    capability=BLOB_URN,
                    refers_to=refers_to,
                )
            ]
        )


class BlobGetResponse(ResponseType):
    """The answer to a Blob/get: as other /gets', with no state, as blobs have none."""

    account_id = Reference[Self, ID](ID)
    list = ListReference[Self, Blob](Blob)
    not_found = NullListReference[Self, ID](ID, default=None)


class BlobInfo(ResponseType):
    """A blob Blob/lookup looked for, and the ids of the objects using it, by type."""

    id = Reference[Self, ID](ID)
    matched_ids = DictReference[Self, str, list[ID]](str, list[ID])


class BlobLookupResponse(ResponseType):
    """The answer to a Blob/lookup."""

    account_id = NullReference[Self, ID](ID, default=None)
    list = ListReference[Self, BlobInfo](BlobInfo)
    not_found = NullListReference[Self, ID](ID, default=None)


__all__ = [
    "BLOB_URN",
    "Blob",
    "BlobGetResponse",
    "BlobInfo",
    "BlobLookupResponse",
    "BlobUploadResponse",
    "CreatedBlob",
    "DataSource",
    "UploadObject",
]
