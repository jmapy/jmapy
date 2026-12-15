# Copyright (c) 2026 Nathan Zilora
# SPDX-License-Identifier: MIT

# pyright: reportUnannotatedClassAttribute=false
from collections.abc import Iterable, Mapping
from typing import Any, Self

from jmapy.models import ID
from jmapy.orm.base import (
    DictReference,
    ListReference,
    NullDictReference,
    NullListReference,
    NullReference,
    PatchPath,
    Reference,
    ReferenceBase,
    date,
    is_date,
    serialize_obj,
)

from .base import (
    DEFAULT,
    DEFAULT_ACCOUNT,
    MethodCall,
    MethodChain,
    MethodResponse,
    _DataType,  # pyright: ignore[reportPrivateUsage]
    bind_arg,
)

type PatchKey[T] = (
    Reference[T, Any]
    | ListReference[T, Any]
    | DictReference[T, Any, Any]
    | PatchPath
    | str
)
"""
What a patch sets: a property, `Email.keywords`; one inside it,
`Email.keywords["$seen"]`; or the path of one as RFC 8620 writes it,
"keywords/$seen".
"""

type Patch[T] = Mapping[PatchKey[T], Any]
"""The changes to one object that an update makes (RFC 8620, section 5.3)."""


def patch_key(key: PatchKey[Any]) -> str:
    """Write `key` as a patch names it: a JSON pointer without its first slash."""
    return (key if isinstance(key, str) else key.path).removeprefix("/")


def _patch_value(key: PatchKey[Any], value: Any) -> Any:  # noqa: ANN401  # pyright: ignore[reportAny]
    """Give `value` as a patch of `key` sends it: a Date property's keeps its offset."""
    if isinstance(key, ReferenceBase) and is_date(key.__ref_type__):
        return serialize_obj(value, date)  # pyright: ignore[reportAny]
    return value  # pyright: ignore[reportAny]


def resolve_update(update: Mapping[ID, Patch[Any]]) -> dict[ID, dict[str, Any]]:
    """Write the patches of `update`, by object id, as a /set sends them."""
    return {
        object_id: {
            patch_key(key): _patch_value(key, value)
            for key, value in patch.items()  # pyright: ignore[reportAny]
        }
        for object_id, patch in update.items()
    }


class SetError(_DataType):
    """
    Why a /set didn't create, update or destroy an object (RFC 8620, section 5.3).

    A server may say more, as a capability's own errors do; that is kept too, under
    the names the server gives it.
    """

    type = Reference[Self, str](str)
    description = NullReference[Self, str](str)
    properties = NullListReference[Self, str](str, default=None)
    """The properties that were invalid, for invalidProperties."""
    existing_id = NullReference[Self, ID](ID, default=None)
    """The id of the object it would have duplicated, for alreadyExists."""


class SetResponse[T](_DataType):
    account_id = Reference[Self, ID](ID)
    old_state = NullReference[Self, str | None](str | None)
    new_state = Reference[Self, str](str)
    created = NullDictReference[Self, ID, T](ID, T, default=None)
    updated = NullDictReference[Self, ID, T | None](ID, T | None, default=None)
    destroyed = NullListReference[Self, ID](ID, default=None)
    not_created = NullDictReference[Self, ID, SetError](ID, SetError, default=None)
    not_updated = NullDictReference[Self, ID, SetError](ID, SetError, default=None)
    not_destroyed = NullDictReference[Self, ID, SetError](ID, SetError, default=None)


class SettableData(MethodResponse):
    @classmethod
    # Not Self: pyright, checking an override, reads a Self inside MethodChain[...]
    # as this class, and refuses every subclass's.
    def set[T: SettableData](  # noqa: PYI019
        cls: type[T],
        if_in_state: str | Reference[Any, str] | None = None,
        create: Mapping[ID, T] | DictReference[Any, ID, T] | None = None,
        update: Mapping[ID, Patch[T]] | None = None,
        destroy: Iterable[ID] | ListReference[Any, ID] | None = None,
        account_id: ID | Reference[Any, ID] | DEFAULT_ACCOUNT = DEFAULT,
    ) -> "MethodChain[SetResponse[T]]":
        """
        Create, update and destroy objects of this type.

        Each update is a patch: the properties it names change, the rest stay. A
        property inside another can be named alone, `Email.keywords["$seen"]`, or
        by path, "keywords/$seen".
        """
        model_name = getattr(cls, "__data_type_name__", cls.__name__)
        method_name = f"{model_name}/set"

        resolved_updates = None if update is None else resolve_update(update)

        return MethodChain(
            [
                MethodCall(
                    method_name,
                    {
                        **bind_arg("accountId", account_id),
                        **bind_arg("ifInState", if_in_state),
                        **bind_arg("create", create),
                        **bind_arg("update", resolved_updates),
                        **bind_arg("destroy", destroy),
                    },
                    cls.__new_call_id__(),
                    SetResponse[cls],
                    None,
                )
            ]
        )
