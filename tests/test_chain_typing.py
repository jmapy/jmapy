# Copyright (c) 2026 Nathan Zilora
# SPDX-License-Identifier: MIT

"""
The types a method chain and its response carry, checked by basedpyright.

The assert_type calls are what these tests are for; at run time they only check
the order of the calls and the result references between them.
"""

from typing import Self, assert_type

from jmapy.models import ID
from jmapy.orm.base import AnyChain, DataType, MethodChain, Reference
from jmapy.orm.changes import ChangableData, ChangesResponse
from jmapy.orm.get import GetResponse, GettableData
from jmapy.orm.query import QueryableData, QueryResponse
from jmapy.orm.set import SetResponse, SettableData
from tests.test_response import respond


class Task(QueryableData, GettableData, SettableData, ChangableData, DataType):  # pyright: ignore[reportUnsafeMultipleInheritance]
    id: Reference[Self, ID] = Reference[Self, ID](ID, init=False)
    title: Reference[Self, str] = Reference[Self, str](str)


def test_each_call_added_is_typed_after_the_ones_before() -> None:
    query = Task.query()
    got = query.then(lambda found: Task.get(found.ids))
    removed = got.then(Task.set(destroy=["t1"]))

    _ = assert_type(query, MethodChain[QueryResponse])
    _ = assert_type(got, MethodChain[QueryResponse, GetResponse[Task]])
    _ = assert_type(
        removed, MethodChain[QueryResponse, GetResponse[Task], SetResponse[Task]]
    )
    assert [call.method_name for call in removed.calls] == [
        "Task/query",
        "Task/get",
        "Task/set",
    ]


def test_a_function_gets_the_last_call_and_may_add_several() -> None:
    chain = (
        Task.query()
        .then(Task.get(["t1"]))
        .then(
            lambda got: Task.changes(got.state).then(
                lambda changes: Task.get(changes.created)
            )
        )
    )

    _ = assert_type(
        chain,
        MethodChain[
            QueryResponse, GetResponse[Task], ChangesResponse, GetResponse[Task]
        ],
    )
    get, changes, created = chain.calls[1:]
    assert changes.args["#sinceState"]["resultOf"] == get.call_id
    assert created.args["#ids"]["resultOf"] == changes.call_id


def test_three_calls_can_be_added_at_once_and_more_lose_their_types() -> None:
    three = Task.query().then(
        lambda found: (
            Task.get(found.ids).then(Task.set(destroy=["t1"])).then(Task.changes("1"))
        )
    )
    four = Task.query().then(
        Task.get(["t1"])
        .then(Task.get(["t2"]))
        .then(Task.get(["t3"]))
        .then(Task.get(["t4"]))
    )

    _ = assert_type(
        three,
        MethodChain[
            QueryResponse, GetResponse[Task], SetResponse[Task], ChangesResponse
        ],
    )
    _ = assert_type(four, AnyChain)
    assert len(four.calls) == 5


def test_a_response_is_typed_like_its_chain() -> None:
    chain = Task.query().then(lambda found: Task.get(found.ids))
    response = respond(
        chain,
        (
            "Task/query",
            {
                "accountId": "a1",
                "queryState": "q1",
                "canCalculateChanges": False,
                "position": 0,
                "ids": ["t1"],
            },
        ),
        (
            "Task/get",
            {
                "accountId": "a1",
                "state": "1",
                "list": [{"id": "t1", "title": "Write"}],
                "notFound": [],
            },
        ),
    )

    first = response.expect_first()
    found, got = response.expect_all()

    _ = assert_type(first, QueryResponse)
    _ = assert_type(found, QueryResponse)
    _ = assert_type(got, GetResponse[Task])
    assert first.ids == ["t1"]
    assert [task.title for task in got.list] == ["Write"]
