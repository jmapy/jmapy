# Copyright (c) 2026 Nathan Zilora
# SPDX-License-Identifier: MIT

# pyright: reportUnannotatedClassAttribute=false
import datetime as dt
from collections.abc import Iterable
from typing import Any, Self

from jmapy.models import ID
from jmapy.orm.filtering import Comparator, FilterCondition, FilterOperator

from .base import (
    DEFAULT,
    DEFAULT_ACCOUNT,
    ListReference,
    MethodCall,
    MethodChain,
    MethodResponse,
    NullReference,
    Reference,
    _DataType,  # pyright: ignore[reportPrivateUsage]
    bind_arg,
)


class AddedItem(_DataType):
    id = Reference[Self, ID](ID)
    index = Reference[Self, int](int)


class QueryChangesResponse[T](_DataType):
    account_id = Reference[Self, ID](ID)
    old_query_state = Reference[Self, str](str)
    new_query_state = Reference[Self, str](str)
    # Only there when the call asked for calculateTotal (RFC 8620, section 5.6).
    total = NullReference[Self, int](int)
    removed = ListReference[Self, ID](ID)
    added = ListReference[Self, AddedItem](AddedItem)


class QueryChangableData(MethodResponse):
    type QCSortableReference = (
        Reference[Any, str]
        | Reference[Any, int]
        | Reference[Any, bool]
        | Reference[Any, dt.datetime]
    )

    @classmethod
    # Not Self: pyright, checking an override, reads a Self inside MethodChain[...]
    # as this class, and refuses every subclass's.
    def query_changes[T: QueryChangableData](  # noqa: PYI019
        cls: type[T],
        since_query_state: str,
        filter: FilterOperator | FilterCondition | None = None,  # noqa: A002
        sort: Iterable[Comparator | QCSortableReference] | None = None,
        max_changes: int | None = None,
        up_to_id: ID | None = None,
        calculate_total: bool | None = None,
        account_id: ID | Reference[Any, ID] | DEFAULT_ACCOUNT = DEFAULT,
    ) -> "MethodChain[QueryChangesResponse[T]]":
        model_name = getattr(cls, "__data_type_name__", cls.__name__)
        method_name = f"{model_name}/queryChanges"

        if sort is not None:
            resolved_sort = [
                (item if isinstance(item, Comparator) else Comparator(item.attr_name))
                for item in sort
            ]
        else:
            resolved_sort = None

        return MethodChain(
            [
                MethodCall(
                    method_name,
                    {
                        **bind_arg("accountId", account_id),
                        **bind_arg("filter", filter),
                        **bind_arg("sort", resolved_sort),
                        **bind_arg("sinceQueryState", since_query_state),
                        **bind_arg("maxChanges", max_changes),
                        **bind_arg("upToId", up_to_id),
                        **bind_arg("calculateTotal", calculate_total),
                    },
                    cls.__new_call_id__(),
                    QueryChangesResponse[cls],
                    None,
                )
            ]
        )
