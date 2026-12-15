# Copyright (c) 2026 Nathan Zilora
# SPDX-License-Identifier: MIT

# pyright: reportUnannotatedClassAttribute=false
from collections.abc import Iterable
from typing import Any, Self

from jmapy.models import ID
from jmapy.orm.base import ListReference, Reference

from .base import (
    DEFAULT,
    DEFAULT_ACCOUNT,
    MethodCall,
    MethodChain,
    MethodResponse,
    ReferenceBase,
    _DataType,  # pyright: ignore[reportPrivateUsage]
    bind_arg,
)


class CallError[T]: ...


class GetResponse[T](_DataType):
    account_id = Reference[Self, str](str)
    state = Reference[Self, str](str)
    list = ListReference[Self, T](T)
    not_found = ListReference[Self, ID](ID)


class TooManyIDs[T](CallError[GetResponse[T]]): ...


class GettableData(MethodResponse):
    @classmethod
    # Not Self: pyright, checking an override, reads a Self inside MethodChain[...]
    # as this class, and refuses every subclass's.
    def get[T: GettableData](  # noqa: PYI019
        cls: type[T],
        ids: Iterable[ID] | ReferenceBase[Any, list[ID]] | None = None,
        properties: Iterable[str | ReferenceBase[T, Any]]
        | ListReference[Any, str]
        | None = None,
        account_id: ID | Reference[Any, ID] | DEFAULT_ACCOUNT = DEFAULT,
    ) -> "MethodChain[GetResponse[T]]":
        model_name = getattr(cls, "__data_type_name__", cls.__name__)
        method_name = f"{model_name}/get"

        if isinstance(properties, Iterable):
            properties = [
                prop if isinstance(prop, str) else prop.attr_name for prop in properties
            ]

        return MethodChain(
            [
                MethodCall(
                    method_name,
                    {
                        **bind_arg("accountId", account_id),
                        **bind_arg("ids", ids, keep_none=True),
                        **bind_arg("properties", properties),
                    },
                    cls.__new_call_id__(),
                    GetResponse[cls],
                    None,
                )
            ]
        )
