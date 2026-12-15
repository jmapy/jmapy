# Copyright (c) 2026 Nathan Zilora
# SPDX-License-Identifier: MIT

import pytest

from jmapy.capability.core import Core
from jmapy.errors import JMAPYMethodError, JMAPYResponseError
from jmapy.models import JMAPResponse
from jmapy.orm.base import MethodChain
from jmapy.orm.changes import ChangesResponse
from jmapy.orm.get import GetResponse
from jmapy.orm.set import SetResponse
from jmapy.response import Response
from tests.fakes import JSON, Note

CHANGES: JSON = {
    "accountId": "a1",
    "oldState": "1",
    "newState": "2",
    "hasMoreChanges": False,
    "created": ["n2"],
    "updated": [],
    "destroyed": [],
}
NOTES: JSON = {
    "accountId": "a1",
    "state": "2",
    "list": [{"id": "n2", "title": "Chores"}],
    "notFound": [],
}


def respond[*Ts](chain: MethodChain[*Ts], *results: tuple[str, JSON]) -> Response[*Ts]:
    """Answer each call of `chain` with a result, in order, as a server would."""
    invocations = [
        [name, data, call.call_id]
        for call, (name, data) in zip(chain.calls, results, strict=True)
    ]
    return Response(
        JMAPResponse.model_validate(
            {"methodResponses": invocations, "sessionState": "s9"}
        ),
        tuple(chain.calls),
    )


def test_results_can_be_found_by_type_or_tag() -> None:
    response = respond(
        Note.changes("1").then(Note.get(["n2"]).tag("notes")),
        ("Note/changes", CHANGES),
        ("Note/get", NOTES),
    )

    changes = response.get(ChangesResponse)
    by_type = response.get(GetResponse[Note])
    by_tag = response.get(GetResponse[Note], "notes")

    assert isinstance(changes, ChangesResponse)
    assert changes.created == ["n2"]
    assert isinstance(by_type, GetResponse)
    assert isinstance(by_tag, GetResponse)
    assert (
        [n.title for n in by_type.list] == [n.title for n in by_tag.list] == ["Chores"]
    )
    assert response.state == "s9"


def test_finding_a_result_that_was_not_asked_for_raises() -> None:
    response = respond(Note.get(["n2"]), ("Note/get", NOTES))

    with pytest.raises(IndexError, match="No call found using the tag 'other'"):
        _ = response.get(GetResponse[Note], "other")
    with pytest.raises(IndexError, match="No call was expected to return"):
        _ = response.get(ChangesResponse)
    with pytest.raises(TypeError, match="Both 'tag' and 'index'"):
        _ = response.get(GetResponse[Note], "notes", index=0)  # pyright: ignore[reportCallIssue, reportUnknownVariableType]


def test_results_can_be_found_by_index() -> None:
    response = respond(
        Core.echo({"a": 1}).then(Core.echo({"b": 2})),
        ("Core/echo", {"a": 1}),
        ("Core/echo", {"b": 2}),
    )

    assert response.get(dict[str, int], index=0) == {"a": 1}
    assert response.get(dict[str, int], index=-1) == {"b": 2}
    with pytest.raises(IndexError, match="No response found at index 2"):
        _ = response.get(dict[str, int], index=2)


def test_a_method_error_reads_as_a_failure_of_its_call() -> None:
    changes = respond(
        Note.changes("9"), ("error", {"type": "cannotCalculateChanges"})
    ).get(ChangesResponse)
    notes = respond(Note.get(["n2"]), ("error", {"type": "requestTooLarge"})).get(
        GetResponse[Note]
    )
    echo = respond(Core.echo({"a": 1}), ("error", {"type": "forbidden"})).get(
        dict[str, int], index=0
    )

    assert not isinstance(changes, ChangesResponse)
    assert changes.details == {"type": "cannotCalculateChanges"}
    assert changes.is_error() is True
    # The failures of a type's response class too, as GetResponse[Note] is.
    assert not isinstance(notes, GetResponse)
    assert notes.details == {"type": "requestTooLarge"}
    assert not isinstance(echo, dict)
    assert echo.details == {"type": "forbidden"}


def test_a_method_error_the_call_cannot_give_raises() -> None:
    response = respond(Note.get(["n2"]), ("error", {"type": "cannotCalculateChanges"}))

    with pytest.raises(JMAPYMethodError, match="cannotCalculateChanges"):
        _ = response.get(GetResponse[Note])


def test_expected_results_validate_in_call_order() -> None:
    response = respond(
        Note.changes("1").then(Note.get(["n2"])),
        ("Note/changes", CHANGES),
        ("Note/get", NOTES),
    )

    changes, notes = response.expect_all()

    assert changes.new_state == "2"
    assert [n.id for n in notes.list] == ["n2"]
    assert response.expect_first().created == ["n2"]


def test_expecting_a_result_that_is_a_method_error_raises() -> None:
    failed = respond(
        Note.changes("1").then(Note.get(["n2"])),
        ("Note/changes", CHANGES),
        ("error", {"type": "serverFail", "description": "disk full"}),
    )
    first_failed = respond(
        Note.changes("9"), ("error", {"type": "cannotCalculateChanges"})
    )
    get_call = failed._call[1].call_id  # pyright: ignore[reportPrivateUsage]  # noqa: SLF001

    with pytest.raises(JMAPYMethodError) as error:
        _ = failed.expect_all()
    with pytest.raises(JMAPYMethodError) as first_error:
        _ = first_failed.expect_first()

    assert (error.value.type, error.value.call_id) == ("serverFail", get_call)
    assert str(error.value) == (
        f"Error during method call '{get_call}': serverFail. "
        "The following information was included: 'disk full'."
    )
    assert first_error.value.description is None
    assert str(first_error.value).endswith(": cannotCalculateChanges.")


SET: JSON = {
    "accountId": "a1",
    "oldState": "1",
    "newState": "2",
    "updated": {"n2": None},
}


def answered[*Ts](
    chain: MethodChain[*Ts], *invocations: tuple[str, JSON, str]
) -> Response[*Ts]:
    """Answer `chain` with `invocations`, as they are: ids and order as given."""
    return Response(
        JMAPResponse.model_validate(
            {"methodResponses": invocations, "sessionState": "s9"}
        ),
        tuple(chain.calls),
    )


def test_responses_pair_with_their_calls_by_id_past_one_the_server_added() -> None:
    chain = Note.set(update={"n1": {"title": "x"}}).then(Note.get(["n2"]).tag("notes"))
    set_id, get_id = (call.call_id for call in chain.calls)
    added = {**SET, "oldState": "2", "newState": "3"}
    response = answered(
        chain,
        ("Note/set", SET, set_id),
        # What a /copy with onSuccessDestroyOriginal adds (RFC 8620, section 5.4).
        ("Note/set", added, set_id),
        ("Note/get", NOTES, get_id),
    )

    updated, notes = response.expect_all()
    implicit = response.implicit(SetResponse[Note])

    assert updated.new_state == "2"
    assert [n.title for n in notes.list] == ["Chores"]
    assert implicit.new_state == "3"
    assert response.expect_first().new_state == "2"
    by_tag = response.get(GetResponse[Note], "notes")
    assert isinstance(by_tag, GetResponse)
    assert by_tag.list[0].id == "n2"


def test_the_response_a_server_added_can_be_found_by_tag() -> None:
    chain = Note.get(["n2"]).then(Note.set(destroy=["n2"]).tag("gone"))
    get_id, set_id = (call.call_id for call in chain.calls)
    response = answered(
        chain,
        ("Note/get", NOTES, get_id),
        ("Note/get", NOTES, get_id),
        ("Note/set", SET, set_id),
        ("error", {"type": "serverFail", "description": "half done"}, set_id),
    )

    assert response.implicit(GetResponse[Note]).list[0].title == "Chores"
    with pytest.raises(JMAPYMethodError, match="serverFail"):
        _ = response.implicit(SetResponse[Note], "gone")


def test_a_call_the_server_added_nothing_to_has_no_implicit_response() -> None:
    chain = Note.get(["n2"]).tag("notes")
    response = answered(chain, ("Note/get", NOTES, chain.calls[0].call_id))

    with pytest.raises(JMAPYResponseError, match="added no response to a call of"):
        _ = response.implicit(SetResponse[Note])
    with pytest.raises(JMAPYResponseError, match="call tagged 'notes'"):
        _ = response.implicit(SetResponse[Note], "notes")


def test_a_call_the_server_left_unanswered_raises() -> None:
    chain = Note.changes("1").then(Note.get(["n2"]).tag("notes"))
    changes_id, get_id = (call.call_id for call in chain.calls)
    response = answered(chain, ("Note/changes", CHANGES, changes_id))

    with pytest.raises(JMAPYResponseError, match=f"no response to the call {get_id}"):
        _ = response.expect_all()
    with pytest.raises(JMAPYResponseError, match=f"no response to the call {get_id}"):
        _ = response.get(GetResponse[Note], "notes")
    with pytest.raises(JMAPYResponseError, match=f"no response to the call {get_id}"):
        _ = response.get(GetResponse[Note])


def test_the_created_ids_are_those_the_server_gave() -> None:
    chain = Core.echo({"a": 1})
    without = answered(chain, ("Core/echo", {"a": 1}, chain.calls[0].call_id))
    with_ids = Response[dict[str, int]](
        JMAPResponse.model_validate(
            {
                "methodResponses": [["Core/echo", {"a": 1}, chain.calls[0].call_id]],
                "sessionState": "s9",
                "createdIds": {"k": "n1"},
            }
        ),
        tuple(chain.calls),
    )

    assert without.created_ids is None
    assert with_ids.created_ids == {"k": "n1"}


def test_calls_get_ids_of_their_own() -> None:
    ids = {call.call_id for _ in range(200) for call in Note.get(["n1"]).calls}
    ids |= {call.call_id for _ in range(200) for call in Core.echo({}).calls}

    assert len(ids) == 400
    assert all(len(i) == len("c_") + 12 for i in ids)
