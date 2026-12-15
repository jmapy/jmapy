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


class QueryResponse(_DataType):
    account_id = Reference[Self, ID](ID)
    query_state = Reference[Self, str](str)
    can_calculate_changes = Reference[Self, bool](bool)
    position = Reference[Self, int](int)
    ids = ListReference[Self, ID](ID)
    # Only there when the query asked for calculateTotal, and only when the server
    # capped the limit (RFC 8620, section 5.5).
    total = NullReference[Self, int](int)
    limit = NullReference[Self, int](int)


class QueryableData(MethodResponse):
    type QSortableReference = (
        Reference[Any, str]
        | Reference[Any, int]
        | Reference[Any, bool]
        | Reference[Any, dt.datetime]
    )

    @classmethod
    def query(
        cls,
        filter: FilterOperator | FilterCondition | None = None,  # noqa: A002
        sort: Iterable[Comparator | QSortableReference] | None = None,
        position: int | None = None,
        anchor: ID | None = None,
        anchor_offset: int | None = None,
        limit: int | None = None,
        calculate_total: bool | None = None,
        account_id: ID | Reference[Any, ID] | DEFAULT_ACCOUNT = DEFAULT,
    ) -> MethodChain[QueryResponse]:
        model_name = getattr(cls, "__data_type_name__", cls.__name__)
        method_name = f"{model_name}/query"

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
                        **bind_arg("position", position),
                        **bind_arg("anchor", anchor),
                        **bind_arg("anchorOffset", anchor_offset),
                        **bind_arg("limit", limit),
                        **bind_arg("calculateTotal", calculate_total),
                    },
                    cls.__new_call_id__(),
                    QueryResponse,
                    None,
                )
            ]
        )
