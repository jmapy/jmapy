# Copyright (c) 2026 Nathan Zilora
# SPDX-License-Identifier: MIT

import copy
import datetime as dt
import types
from collections.abc import Iterable
from typing import Any, Generic, Literal, Self, TypeVar, assert_type, cast, override

import pytest
from pydantic import TypeAdapter, ValidationError

from jmapy.models import ID, Account, Date, UTCDate
from jmapy.orm import and_, not_, or_
from jmapy.orm.base import (
    DEFAULT,
    DEFAULT_ACCOUNT,
    BoundListReferenceAll,
    DataType,
    DictReference,
    ListReference,
    MethodChain,
    NullDictReference,
    NullListReference,
    NullReference,
    Reference,
    ReferenceBase,
    ResponseType,
    _DataType,  # pyright: ignore[reportPrivateUsage]
    bind_arg,
    date,
    is_date,
    serialize_obj,
    utc_date,
)
from jmapy.orm.changes import ChangesResponse
from jmapy.orm.copy import BlobCopyResponse, CopyableData, CopyResponse
from jmapy.orm.filtering import Comparator, FilterCondition, FilterOperator
from jmapy.orm.get import GetResponse, GettableData
from jmapy.orm.query import QueryableData, QueryResponse
from jmapy.orm.query_changes import QueryChangableData, QueryChangesResponse
from jmapy.orm.set import SetError, SetResponse, SettableData
from tests.fakes import ACCOUNT, Note
from tests.util import dump_exec


class Card(QueryableData, QueryChangableData, CopyableData, SettableData, DataType):  # pyright: ignore[reportUnsafeMultipleInheritance]
    id: Reference[Self, ID] = Reference[Self, ID](ID, init=False)
    title: Reference[Self, str] = Reference[Self, str](str)


def test_values_serialize_to_json_types() -> None:
    when = dt.datetime(2026, 10, 30, 12, 0, tzinfo=dt.UTC)

    assert serialize_obj(
        {
            "at": when,
            "tags": ("a", "b"),
            "none": None,
            "score": 1.5,
            "note": Note(title="x"),
            "where": Note.title == "x",
        }
    ) == {
        "at": "2026-10-30T12:00:00Z",
        "tags": ["a", "b"],
        "none": None,
        "score": 1.5,
        "note": {"title": "x"},
        "where": {"title": "x"},
    }
    assert serialize_obj(DEFAULT) is DEFAULT


def test_a_pydantic_model_serializes_by_the_names_the_server_gives_its_fields() -> None:
    sales = {
        "name": "Sales",
        "isPersonal": False,
        "isReadOnly": True,
        "accountCapabilities": {"urn:example:notes": {"canShare": False}},
    }

    # As the accounts of a Principal are kept in a store.
    assert serialize_obj({"a2": Account.model_validate(sales)}) == {"a2": sales}


def test_what_json_has_no_type_for_does_not_serialize() -> None:
    with pytest.raises(ValueError, match=r"Unable to serialize type of '1j'"):
        _ = serialize_obj(1j)  # pyright: ignore[reportAny]


def test_arguments_bind_as_values_or_as_result_references() -> None:
    ids = ListReference[Note, ID](
        ID, result_of="c1", method_name="Note/query", path="/ids"
    )

    assert bind_arg("ids", None) == {}
    assert bind_arg("ids", None, keep_none=True) == {"ids": None}
    assert bind_arg("ids", ["n1"]) == {"ids": ["n1"]}
    assert bind_arg("ids", ids) == {
        "#ids": {"resultOf": "c1", "name": "Note/query", "path": "/ids"}
    }


def test_references_compare_into_filters() -> None:
    assert (Note.title == "x") == FilterCondition("title", "x")
    assert (Note.title != "x") == FilterOperator("NOT", [FilterCondition("title", "x")])
    assert hash(Note.title) == hash("/title")


def test_in_refuses_to_stand_for_a_filter() -> None:
    # Python would make a bool of a filter, and so of every filter the same.
    with pytest.raises(TypeError, match="write the filter as a FilterCondition"):
        _ = "x" in Note.title


def test_filters_of_the_same_operator_merge() -> None:
    a, b, c = (Note.title == letter for letter in "abc")

    assert and_(and_(a, b), or_(c)).to_dict() == {
        "operator": "AND",
        "conditions": [
            {"title": "a"},
            {"title": "b"},
            {"operator": "OR", "conditions": [{"title": "c"}]},
        ],
    }
    assert not_(a).to_dict() == {"operator": "NOT", "conditions": [{"title": "a"}]}


def test_comparators_name_only_what_is_set() -> None:
    assert Comparator(
        "title", is_ascending=False, collation="i;unicode-casemap", keyword="$seen"
    ).to_dict() == {
        "property": "title",
        "isAscending": False,
        "collation": "i;unicode-casemap",
        "keyword": "$seen",
    }


def test_queries_sort_by_comparators_and_references() -> None:
    newest_first = Comparator("title", is_ascending=False)

    [query, changes] = dump_exec(
        Card.query(sort=[newest_first, Card.title], anchor="c9", anchor_offset=-1).then(
            Card.query_changes("q1", sort=[newest_first, Card.title], up_to_id="c9")
        )
    )

    sort = [{"property": "title", "isAscending": False}, {"property": "title"}]
    assert query[1] == {
        "accountId": "x",
        "sort": sort,
        "anchor": "c9",
        "anchorOffset": -1,
    }
    assert changes[1] == {
        "accountId": "x",
        "sort": sort,
        "sinceQueryState": "q1",
        "upToId": "c9",
    }


def test_queries_without_a_sort_leave_it_out() -> None:
    [query, changes] = dump_exec(
        Card.query(Card.title == "x", calculate_total=True).then(
            Card.query_changes("q1", max_changes=5, calculate_total=False)
        )
    )

    assert query[1] == {
        "accountId": "x",
        "filter": {"title": "x"},
        "calculateTotal": True,
    }
    assert changes[1] == {
        "accountId": "x",
        "sinceQueryState": "q1",
        "maxChanges": 5,
        "calculateTotal": False,
    }


def test_gets_can_name_properties_by_reference() -> None:
    [call] = dump_exec(Note.get(["n1"], properties=[Note.title, "id"]))

    assert call[1] == {"accountId": "x", "ids": ["n1"], "properties": ["title", "id"]}


def test_copies_carry_every_condition() -> None:
    chain = Card.copy(
        "a2",
        ACCOUNT,
        {"k1": Card(title="x")},
        if_from_in_state="5",
        if_in_state="6",
        on_success_destroy_original=True,
        destroy_from_if_in_state="7",
    )

    [call] = dump_exec(chain)
    assert call[:2] == (
        "Card/copy",
        {
            "fromAccountId": "a2",
            "ifFromInState": "5",
            "accountId": ACCOUNT,
            "ifInState": "6",
            "create": {"k1": {"title": "x"}},
            "onSuccessDestroyOriginal": True,
            "destroyFromIfInState": "7",
        },
    )
    assert chain.calls[0].resp_cls is CopyResponse[Card]


def test_later_calls_refer_to_values_and_maps_in_earlier_results() -> None:
    request = dump_exec(
        Note.changes("1")
        .then(lambda changes: Note.changes(changes.new_state))
        .then(
            Card.copy("a2", ACCOUNT, {"k1": Card(title="x")}).then(
                lambda copied: Card.set(create=copied.created)
            )
        )
    )

    first, second, copy, created = (call[2] for call in request)
    assert request[1][1]["#sinceState"] == {
        "resultOf": first,
        "name": "Note/changes",
        "path": "/newState",
    }
    assert request[3][1]["#create"] == {
        "resultOf": copy,
        "name": "Card/copy",
        "path": "/created",
    }
    assert len({first, second, copy, created}) == 4


def test_list_references_reach_into_their_items() -> None:
    kept: list[object] = []

    def keep(notes: type[GetResponse[Note]]) -> MethodChain[GetResponse[Note]]:
        kept.extend((notes.list.all, notes.list[0]))
        return Note.get(["n2"])

    [first, _] = Note.get(["n1"]).then(keep).calls
    every, one = cast("list[BoundListReferenceAll[Note]]", kept)
    result = {"resultOf": first.call_id, "name": "Note/get"}

    assert cast("Reference[Note, str]", every.title).to_dict() == {
        **result,
        "path": "/list/*/title",
    }
    assert bind_arg("note", one) == {"#note": {**result, "path": "/list/0"}}
    # Names like copy's own aren't taken for properties of the items.
    assert copy.copy(every).to_dict() == {**result, "path": "/list/*"}


def test_a_reference_to_all_items_names_their_properties() -> None:
    everything = BoundListReferenceAll(Note, "c1", "Note/get", "/list/*")
    titles = cast("Reference[Note, str]", everything.sort_title)

    assert titles.to_dict() == {
        "resultOf": "c1",
        "name": "Note/get",
        "path": "/list/*/sortTitle",
    }
    assert hash(everything) == hash("/list/*")


def test_missing_lists_are_errors_unless_nullable() -> None:
    with pytest.raises(ValueError, match="attribute is not nullable"):
        _ = ChangesResponse(created=None).created

    assert SetResponse[Note](destroyed=None).destroyed is None
    assert SetResponse[Note](not_destroyed=None).not_destroyed is None


def test_objects_from_the_server_raise_on_properties_it_left_out() -> None:
    note = TypeAdapter(Note).validate_python({"id": "n1"})

    assert note.id == "n1"
    with pytest.raises(TypeError, match="Accessing unset value"):
        _ = note.title
    assert repr(note) == "Note(id='n1', title=<Not Provided>)"
    assert note.to_dict() == {"id": "n1"}
    assert note.raise_on_error() is note
    assert note.is_error() is False


def test_properties_can_be_set_on_objects() -> None:
    note = Note(title="x")
    note.title = "y"

    assert note.title == "y"
    assert note.to_dict() == {"title": "y"}


class Draft(DataType):
    subject: NullReference[Self, str] = NullReference[Self, str](str, default=None)
    to: NullListReference[Self, str] = NullListReference[Self, str](str, default=None)
    flags: NullDictReference[Self, str, bool] = NullDictReference[Self, str, bool](
        str, bool, default=None
    )


def test_nullable_properties_take_none_when_made_and_when_set() -> None:
    # The type checker reads this file too: it refused each None here before.
    draft = Draft(subject=None, to=None, flags=None)
    assert draft.to_dict() == {"subject": None, "to": None, "flags": None}

    draft.subject, draft.to, draft.flags = "Hi", ["a@example.com"], {"urgent": True}
    assert draft.to_dict() == {
        "subject": "Hi",
        "to": ["a@example.com"],
        "flags": {"urgent": True},
    }

    draft.subject, draft.to, draft.flags = None, None, None
    assert (draft.subject, draft.to, draft.flags) == (None, None, None)


def test_objects_validate_from_dicts_models_and_themselves() -> None:
    adapter = TypeAdapter(Note)
    note = Note(title="x")
    model = Note.__pydantic_model__.model_validate({"title": "y"})

    assert adapter.validate_python(note) is note
    assert adapter.validate_python(model).title == "y"
    with pytest.raises(TypeError, match="Expected dict or Note, got <class 'int'>"):
        _ = adapter.validate_python(42)


def test_generic_aliases_of_data_types_do_not_validate() -> None:
    # jmapy subscripts data types into classes, never into generic aliases, so this
    # branch is only reachable by building an alias by hand; see the report.
    alias = types.GenericAlias(GetResponse, (Note,))

    with pytest.raises(TypeError, match="parametrized"):
        _ = TypeAdapter(alias)  # pyright: ignore[reportUnknownVariableType]


class Pair[K, V](_DataType):
    key: Reference[Self, K] = Reference[Self, K](K)
    values: ListReference[Self, V] = ListReference[Self, V](V)
    lookup: DictReference[Self, K, V] = DictReference[Self, K, V](K, V)


T = TypeVar("T")


class Box(_DataType, Generic[T]):  # noqa: UP046
    item: Reference[Self, T] = Reference[Self, T](T)


def test_generic_data_types_validate_their_type_arguments() -> None:
    pair = TypeAdapter(Pair[str, int]).validate_python(
        {"key": "a", "values": [1, "2"], "lookup": {"a": 3}}
    )
    box = TypeAdapter(Box[int]).validate_python({"item": "4"})

    assert (pair.key, pair.values, pair.lookup) == ("a", [1, 2], {"a": 3})
    assert box.item == 4
    assert Pair[str, int] is Pair[str, int]
    assert Pair[str, int].__name__ == "Pair[str,int]"


def test_type_arguments_reach_into_unions() -> None:
    # SetResponse's updated maps ids to `T | None`: T there is the data type too.
    response = TypeAdapter(SetResponse[Note]).validate_python(
        {
            "accountId": ACCOUNT,
            "newState": "2",
            "updated": {"n1": {"title": "Renamed"}, "n2": None},
        }
    )

    updated = response.updated or {}
    assert isinstance(updated["n1"], Note)
    assert updated["n1"].title == "Renamed"
    assert updated["n2"] is None


class Folder(DataType):
    name: Reference[Self, str] = Reference[Self, str](str)
    parent: NullReference[Self, "Folder"] = NullReference[Self, "Folder"](
        cast("type[Folder]", Self)
    )


def test_a_reference_to_self_refers_to_its_class() -> None:
    root = TypeAdapter(Folder).validate_python({"name": "root"})

    assert Folder.parent.__ref_type__ is Folder
    assert root.parent is None


def test_a_type_that_holds_itself_validates_at_every_depth() -> None:
    leaf = TypeAdapter(Folder).validate_python(
        {"name": "c", "parent": {"name": "b", "parent": {"name": "a"}}}
    )

    assert isinstance(leaf.parent, Folder)
    assert isinstance(leaf.parent.parent, Folder)
    assert (leaf.name, leaf.parent.name, leaf.parent.parent.name) == ("c", "b", "a")
    assert leaf.parent.parent.parent is None


class Event(DataType):
    kind: Reference[Self, Literal["event"]] = Reference[Self, Literal["event"]](
        Literal["event"], init=False
    )
    mode: Reference[Self, Literal["a", "b"]] = Reference[Self, Literal["a", "b"]](
        Literal["a", "b"], init=False
    )


def test_single_literal_properties_fill_themselves_in() -> None:
    event = Event()

    assert event.kind == "event"
    with pytest.raises(TypeError, match="Accessing unset value"):
        _ = event.mode
    assert event.value_of(Event.mode) is None
    assert event.to_dict() == {"kind": "event"}


class Shelf(DataType):
    name: Reference[Self, str] = Reference[Self, str](str)
    books: ListReference[Self, str] = ListReference[Self, str](str, default=None)
    labels: DictReference[Self, str, str] = DictReference[Self, str, str](
        str, str, default=None
    )


def test_lists_and_maps_raise_when_unset_too() -> None:
    made = Shelf(name="a")
    fetched = TypeAdapter(Shelf).validate_python({"name": "b"})

    for shelf in (made, fetched):
        with pytest.raises(TypeError, match="Accessing unset value"):
            _ = shelf.books
        with pytest.raises(TypeError, match="Accessing unset value"):
            _ = shelf.labels


class DatedCard(Card):
    at: Reference[Self, dt.datetime] = Reference[Self, dt.datetime](dt.datetime)


class UntitledCard(Card):
    title: NullReference[Self, str] = NullReference[Self, str](str)  # pyright: ignore[reportIncompatibleVariableOverride]


def test_subclasses_validate_the_properties_they_inherit() -> None:
    card = TypeAdapter(DatedCard).validate_python(
        {"id": "c1", "title": "x", "at": "2026-10-30T12:00:00Z"}
    )
    untitled = TypeAdapter(UntitledCard).validate_python({"id": "c2"})

    assert (card.id, card.title) == ("c1", "x")
    assert card.at == dt.datetime(2026, 10, 30, 12, tzinfo=dt.UTC)
    assert repr(card).startswith("DatedCard(id='c1', title='x', at=")
    with pytest.raises(ValidationError):
        _ = TypeAdapter(DatedCard).validate_python({"title": ["x"]})
    # A property of the same name replaces the inherited one.
    assert untitled.title is None


class Tagged(DataType):
    data_type: Reference[Self, str] = Reference[Self, str](str, attr_name="@type")


def test_a_property_is_referred_to_by_the_name_the_server_gives_it() -> None:
    assert Tagged.data_type.path == "/@type"
    assert (Tagged.data_type == "x") == FilterCondition("@type", "x")


def test_dates_go_out_as_utc_dates_in_filters_too() -> None:
    noon_in_berlin = dt.datetime(
        2026, 10, 30, 13, 0, tzinfo=dt.timezone(dt.timedelta(hours=1))
    )
    quarter_past = dt.datetime(2026, 10, 30, 12, 0, 0, 250000, tzinfo=dt.UTC)

    assert serialize_obj(FilterCondition("before", noon_in_berlin)) == {
        "before": "2026-10-30T12:00:00Z"
    }
    assert utc_date(quarter_past) == "2026-10-30T12:00:00.250000Z"
    with pytest.raises(ValueError, match="must be timezone-aware"):
        _ = utc_date(dt.datetime(2026, 10, 30, 12, 0))  # noqa: DTZ001


EIGHT_AHEAD = dt.timezone(dt.timedelta(hours=8))


def test_a_date_is_written_at_the_offset_it_has() -> None:
    def moment(*time: int, tzinfo: dt.tzinfo) -> dt.datetime:
        return dt.datetime(2014, 10, 30, *time, tzinfo=tzinfo)

    # As RFC 8620 (section 1.4) writes them.
    assert date(moment(14, 12, tzinfo=EIGHT_AHEAD)) == "2014-10-30T14:12:00+08:00"
    assert date(moment(6, 12, tzinfo=dt.UTC)) == "2014-10-30T06:12:00Z"
    # No fraction of a second, unless it has one.
    assert (
        date(moment(14, 12, 0, 250000, tzinfo=EIGHT_AHEAD))
        == "2014-10-30T14:12:00.250000+08:00"
    )
    behind = dt.timezone(-dt.timedelta(hours=3, minutes=30))
    assert date(moment(2, 42, tzinfo=behind)) == "2014-10-30T02:42:00-03:30"
    # An offset of no hours is UTC, whatever its zone is called.
    assert date(moment(6, 12, tzinfo=dt.timezone(dt.timedelta(0), "GMT"))) == (
        "2014-10-30T06:12:00Z"
    )
    # Nor can a Date say an offset with seconds to it, as local mean times have.
    mean_time = dt.timezone(dt.timedelta(minutes=53, seconds=28))
    assert date(moment(7, 5, 28, tzinfo=mean_time)) == "2014-10-30T06:12:00Z"
    with pytest.raises(ValueError, match="must be timezone-aware"):
        _ = date(dt.datetime(2014, 10, 30, 14, 12))  # noqa: DTZ001


class Letter(SettableData, DataType):  # pyright: ignore[reportUnsafeMultipleInheritance]
    """A type with a date of each kind, as an Email has (RFC 8621, section 4.1)."""

    id: Reference[Self, str] = Reference[Self, str](str, init=False)
    received_at: Reference[Self, UTCDate] = Reference[Self, UTCDate](UTCDate)
    filed_at: Reference[Self, dt.datetime] = Reference[Self, dt.datetime](dt.datetime)
    read_at: ListReference[Self, Date] = ListReference[Self, Date](Date)
    seen_at: DictReference[Self, str, Date] = DictReference[Self, str, Date](str, Date)
    sent_at: NullReference[Self, Date] = NullReference[Self, Date](Date, default=None)


class Postcard(Letter):
    stamped_at: Reference[Self, Date | None] = Reference[Self, Date | None](
        Date | None, default=None
    )


def test_a_property_that_is_a_date_keeps_its_offset_and_the_others_are_utc() -> None:
    moment = dt.datetime(2014, 10, 30, 14, 12, tzinfo=EIGHT_AHEAD)
    letter = Postcard(
        sent_at=moment,
        received_at=moment,
        filed_at=moment,
        read_at=[moment],
        seen_at={"by": moment},
        stamped_at=moment,
    )
    kept, utc = "2014-10-30T14:12:00+08:00", "2014-10-30T06:12:00Z"

    assert letter.to_dict() == {
        "sentAt": kept,
        "receivedAt": utc,
        "filedAt": utc,
        "readAt": [kept],
        "seenAt": {"by": kept},
        "stampedAt": kept,
    }
    # Those of a class are its own and the ones it inherits.
    assert Letter.__dates__ == {"sentAt", "readAt", "seenAt"}
    assert Postcard.__dates__ == {"sentAt", "readAt", "seenAt", "stampedAt"}
    assert is_date(Date)
    assert not is_date(UTCDate)
    assert not is_date(dt.datetime)


def test_a_date_the_server_gave_goes_back_as_it_came() -> None:
    given = {
        "id": "l1",
        "sentAt": "2014-10-30T14:12:00+08:00",
        "receivedAt": "2014-10-30T06:12:00Z",
    }
    letter = TypeAdapter(Letter).validate_python(given)

    assert letter.sent_at == dt.datetime(2014, 10, 30, 6, 12, tzinfo=dt.UTC)
    assert letter.sent_at is not None
    assert letter.sent_at.utcoffset() == dt.timedelta(hours=8)
    assert letter.to_dict() == given


def test_a_patch_of_a_date_keeps_its_offset_too() -> None:
    moment = dt.datetime(2014, 10, 30, 14, 12, tzinfo=EIGHT_AHEAD)
    [call] = Letter.set(
        update={
            "l1": {
                Letter.sent_at: moment,
                Letter.received_at: moment,
                Letter.read_at: [moment],
                # A path says nothing of the type of what is there.
                "seenAt/by": moment,
            }
        },
        account_id="a1",
    ).calls

    assert call.args["update"] == {
        "l1": {
            "sentAt": "2014-10-30T14:12:00+08:00",
            "receivedAt": "2014-10-30T06:12:00Z",
            "readAt": ["2014-10-30T14:12:00+08:00"],
            "seenAt/by": "2014-10-30T06:12:00Z",
        }
    }


def test_properties_left_out_read_as_a_default_through_value_of() -> None:
    fetched = TypeAdapter(Note).validate_python({"id": "n1"})
    made = Note(title="x")

    assert fetched.value_of(Note.id) == "n1"
    assert fetched.value_of(Note.title) is None
    assert fetched.value_of(Note.title, "untitled") == "untitled"
    assert made.value_of(Note.id) is None
    assert made.value_of(Note.title) == "x"


def test_totals_limits_and_error_descriptions_may_be_left_out() -> None:
    query = TypeAdapter(QueryResponse).validate_python(
        {
            "accountId": "a1",
            "queryState": "q1",
            "canCalculateChanges": False,
            "position": 0,
            "ids": [],
        }
    )
    error = TypeAdapter(SetError).validate_python({"type": "forbidden"})

    assert (query.total, query.limit) == (None, None)
    assert error.description is None


def test_capabilities_add_their_own_arguments_to_a_call() -> None:
    blobs = ListReference[Note, ID](
        ID, result_of="c1", method_name="Note/get", path="/list/*/blobId"
    )

    chain = Note.get(["n1"])._with_args(  # pyright: ignore[reportPrivateUsage]  # noqa: SLF001
        {"fetchHTMLBodyValues": True, "maxBodyValueBytes": None, "blobIds": blobs}
    )

    assert dump_exec(chain)[0][1] == {
        "accountId": "x",
        "ids": ["n1"],
        "fetchHTMLBodyValues": True,
        "#blobIds": {"resultOf": "c1", "name": "Note/get", "path": "/list/*/blobId"},
    }


class Ranked(GettableData, QueryChangableData, DataType):  # pyright: ignore[reportUnsafeMultipleInheritance]
    """Overrides standard methods as a capability does, to add an argument."""

    title: Reference[Self, str] = Reference[Self, str](str)

    @override
    @classmethod
    def get(
        cls,
        ids: Iterable[ID] | ReferenceBase[Any, list[ID]] | None = None,
        properties: Iterable[str | ReferenceBase[Self, Any]]
        | ListReference[Any, str]
        | None = None,
        account_id: ID | Reference[Any, ID] | DEFAULT_ACCOUNT = DEFAULT,
        with_rank: bool | None = None,
    ) -> MethodChain[GetResponse[Self]]:
        chain = super().get(ids, properties, account_id)
        return chain._with_args({"withRank": with_rank})  # pyright: ignore[reportPrivateUsage]  # noqa: SLF001

    @override
    @classmethod
    def query_changes(
        cls,
        since_query_state: str,
        filter: FilterOperator | FilterCondition | None = None,
        sort: Iterable[Comparator | QueryableData.QSortableReference] | None = None,
        max_changes: int | None = None,
        up_to_id: ID | None = None,
        calculate_total: bool | None = None,
        account_id: ID | Reference[Any, ID] | DEFAULT_ACCOUNT = DEFAULT,
        with_rank: bool | None = None,
    ) -> MethodChain[QueryChangesResponse[Self]]:
        chain = super().query_changes(
            since_query_state,
            filter,
            sort,
            max_changes,
            up_to_id,
            calculate_total,
            account_id,
        )
        return chain._with_args({"withRank": with_rank})  # pyright: ignore[reportPrivateUsage]  # noqa: SLF001


def test_a_standard_method_can_be_overridden_without_an_ignore() -> None:
    # The type checker reads this file too: it refused both overrides above before.
    get = Ranked.get(["r1"], with_rank=True)
    changes = Ranked.query_changes("q1", sort=[Ranked.title], with_rank=True)

    _ = assert_type(get, MethodChain[GetResponse[Ranked]])
    _ = assert_type(changes, MethodChain[QueryChangesResponse[Ranked]])
    assert dump_exec(get)[0][1] == {"accountId": "x", "ids": ["r1"], "withRank": True}
    assert dump_exec(changes)[0][1] == {
        "accountId": "x",
        "sort": [{"property": "title"}],
        "sinceQueryState": "q1",
        "withRank": True,
    }


class NoteChanges(ChangesResponse):
    updated_properties = ListReference[Self, str](str)  # pyright: ignore[reportUnannotatedClassAttribute]


def test_a_call_can_respond_with_a_type_of_its_own() -> None:
    chain = Note.changes("1")._returning(NoteChanges)  # pyright: ignore[reportPrivateUsage]  # noqa: SLF001

    _ = assert_type(chain, MethodChain[NoteChanges])
    [call] = chain.calls
    assert (call.method_name, call.resp_cls) == ("Note/changes", NoteChanges)
    assert issubclass(NoteChanges, ResponseType)


class Labelled(SettableData, DataType):  # pyright: ignore[reportUnsafeMultipleInheritance]
    id: Reference[Self, ID] = Reference[Self, ID](ID, init=False)
    title: Reference[Self, str] = Reference[Self, str](str)
    tags: DictReference[Self, str, bool] = DictReference[Self, str, bool](str, bool)


def test_a_patch_sets_properties_inside_others_by_subscript_or_path() -> None:
    [call] = Labelled.set(
        update={
            "t1": {
                Labelled.title: "New",
                Labelled.tags["$seen"]: True,
                # Escaped as a JSON pointer is (RFC 6901).
                Labelled.title["a/b"]["~c"]: 1,
                "tags/$flagged": None,
            }
        }
    ).calls

    assert call.args["update"] == {
        "t1": {
            "title": "New",
            "tags/$seen": True,
            "title/a~1b/~0c": 1,
            "tags/$flagged": None,
        }
    }
    assert Labelled.tags["$seen"] == Labelled.tags["$seen"]
    assert hash(Labelled.tags["$seen"]) == hash(Labelled.tags["$seen"])


def test_a_patch_cannot_go_into_an_array() -> None:
    with pytest.raises(TypeError, match="replaces an array whole"):
        _ = Labelled.title[0]  # pyright: ignore[reportArgumentType]
    with pytest.raises(TypeError, match="replaces an array whole"):
        _ = Labelled.tags["$seen"][0]  # pyright: ignore[reportArgumentType]


def test_set_errors_say_which_properties_or_object_they_are_about() -> None:
    invalid = TypeAdapter(SetError).validate_python(
        {"type": "invalidProperties", "properties": ["title"]}
    )
    duplicate = TypeAdapter(SetError).validate_python(
        {"type": "alreadyExists", "existingId": "n1"}
    )
    plain = TypeAdapter(SetError).validate_python({"type": "forbidden"})

    assert invalid.properties == ["title"]
    assert duplicate.existing_id == "n1"
    assert (plain.properties, plain.existing_id, plain.description) == (
        None,
        None,
        None,
    )


def test_copies_say_why_they_did_not_create_an_object() -> None:
    copied = TypeAdapter(CopyResponse[Card]).validate_python(
        {
            "fromAccountId": "a2",
            "accountId": ACCOUNT,
            "oldState": "1",
            "newState": "2",
            "created": None,
            "notCreated": {"k": {"type": "alreadyExists", "existingId": "c9"}},
        }
    )

    assert copied.not_created is not None
    assert copied.not_created["k"].existing_id == "c9"


def test_blob_copies_read_the_blobs_copied_and_not() -> None:
    copied = TypeAdapter(BlobCopyResponse).validate_python(
        {
            "fromAccountId": "a2",
            "accountId": ACCOUNT,
            "copied": {"b1": "b9"},
            "notCopied": {"b2": {"type": "blobNotFound"}},
        }
    )
    nothing = TypeAdapter(BlobCopyResponse).validate_python(
        {"fromAccountId": "a2", "accountId": ACCOUNT}
    )

    assert copied.copied == {"b1": "b9"}
    assert copied.not_copied is not None
    assert copied.not_copied["b2"].type == "blobNotFound"
    assert (nothing.copied, nothing.not_copied) == (None, None)
