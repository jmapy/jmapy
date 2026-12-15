# Copyright (c) 2026 Nathan Zilora
# SPDX-License-Identifier: MIT

from collections.abc import AsyncGenerator, Iterable, Mapping
from itertools import batched
from typing import TYPE_CHECKING, Any, cast, overload

from attr import dataclass
from pydantic import BaseModel, TypeAdapter, ValidationError

from jmapy.capability.blob.blob import BlobLookupResponse
from jmapy.capability.core.push import PushGetResponse, PushSetResponse
from jmapy.errors import (
    BlobLookupFailure,
    ChangesFailure,
    CopyFailure,
    GenericFailure,
    GetFailure,
    JMAPYError,
    JMAPYMethodError,
    JMAPYPaginationError,
    JMAPYResponseError,
    PushSetFailure,
    QueryChangesFailure,
    QueryFailure,
    SetFailure,
)
from jmapy.models import ID, Invocation, JMAPResponse
from jmapy.orm.base import MethodCall, MethodChain, MethodResponse
from jmapy.orm.changes import ChangesResponse
from jmapy.orm.copy import BlobCopyResponse, CopyResponse
from jmapy.orm.get import GetResponse
from jmapy.orm.query import QueryableData, QueryResponse
from jmapy.orm.query_changes import QueryChangesResponse
from jmapy.orm.set import SetResponse

if TYPE_CHECKING:
    from jmapy.session import JMAPSession

JMAPY_VALIDATION_ERROR_MAP = {
    GetResponse: GetFailure,
    ChangesResponse: ChangesFailure,
    SetResponse: SetFailure,
    CopyResponse: CopyFailure,
    BlobCopyResponse: CopyFailure,
    BlobLookupResponse: BlobLookupFailure,
    QueryResponse: QueryFailure,
    QueryChangesResponse: QueryChangesFailure,
    PushGetResponse: GetFailure,
    PushSetResponse: PushSetFailure,
}


class _MethodErrorArguments(BaseModel):
    type: str
    description: str | None = None

    model_config = {"extra": "allow"}  # pyright: ignore[reportUnannotatedClassAttribute]


def _pointer(value: object, path: str) -> object:
    """
    Evaluate the JSON pointer `path` in `value`, as a result reference does.

    A "*" in it maps over a list, flattening the lists it gives (RFC 8620, 3.7).
    """
    if not path:
        return value
    part, _, rest = path.removeprefix("/").partition("/")
    rest = rest and f"/{rest}"
    part = part.replace("~1", "/").replace("~0", "~")
    if isinstance(value, list):
        items = cast("list[object]", value)
        if part != "*":
            return _pointer(items[int(part)], rest)
        found: list[object] = []
        for item in items:
            result = _pointer(item, rest)
            found += (
                cast("list[object]", result) if isinstance(result, list) else [result]
            )
        return found
    return _pointer(cast("dict[str, object]", value)[part], rest)


def _reissue(
    call: MethodCall, drop: Iterable[str], args: Mapping[str, object]
) -> MethodCall:
    """Copy `call` with an id of its own, without the arguments `drop`, with `args`."""
    kept = {k: v for k, v in call.args.items() if k not in drop}  # pyright: ignore[reportAny]
    return call._replace(
        args=kept | dict(args), call_id=MethodResponse.__new_call_id__(), tag=None
    )


def _stateless(get_call: MethodCall) -> MethodCall:
    """Make a /get like `get_call` of no objects, which says only their state."""
    return _reissue(get_call, {"ids", "#ids"}, {"ids": []})


def _page_size(query_call: MethodCall, batch: int) -> int:
    """Give the size of the pages of `query_call`: its limit, but one /get's at most."""
    asked = cast("int | None", query_call.args.get("limit"))
    return min(asked or batch, batch)


def _query_everything(data_type: type[Any], get_call: MethodCall) -> MethodCall:
    """Make a /query of every object of `data_type`, in the account of `get_call`."""
    if not issubclass(data_type, QueryableData):
        msg = (
            f"The server may have more of {get_call.method_name} than it gave, "
            f"but {data_type.__name__} has no /query to page through them with."
        )
        raise JMAPYError(msg)
    [call] = data_type.query(account_id=cast("ID", get_call.args["accountId"])).calls
    return call


def _after(query_call: MethodCall, query: QueryResponse) -> int:
    """
    Give the position of the result after `query`, the page `query_call` asked for.

    From where the server says the page is, as only it knows of one asked for by
    an anchor or from the end; but never from before the position asked for.
    Stalwart says that every page of the objects that configure it is at 0, and
    going by that would ask for the one page forever.
    """
    asked = cast("int | None", query_call.args.get("position")) or 0
    return max(asked, query.position) + len(query.ids)


def _has_more(query: QueryResponse, asked: int | None) -> bool:
    """Tell whether a /query has results past `query`, a page of `asked` asked for."""
    # Past the last result: a page with no ids may not say where it is (RFC 8620
    # erratum 6605), so its position can't be gone on from.
    if not query.ids:
        return False
    if query.total is not None:
        return query.position + len(query.ids) < query.total
    limit = query.limit or asked
    # A server must give every result when asked for no limit, or say what limit
    # it kept to; one that caps them without saying so gives a page that looks like
    # the last, so that page is asked after.
    return len(query.ids) >= limit if limit else bool(query.ids)


@dataclass(slots=True)
class _Watch:
    """
    The state of a type's objects, as each answer on the way through a /query has it.

    A /get says it (RFC 8620, section 5.1), and it changes whenever the objects
    do: every answer saying the same state means the query's pages are of the
    same results. A server that keeps no state for a type says none, as Stalwart
    of the objects that configure it, and so can't tell of a change.
    """

    told: bool = False
    """Whether an answer has come yet."""
    state: str | None = None
    """The state the first answer said, if any, which the others are held to."""
    changed: bool = False
    """Whether an answer said another state."""

    def saw(self, answer: GetResponse[Any]) -> None:
        state = answer.value_of(GetResponse[Any].state)
        if not self.told:
            self.told, self.state = True, state
        self.changed = self.changed or state != self.state


@dataclass(slots=True)
class Response[*Ts]:
    _responses: JMAPResponse
    _call: tuple[MethodCall, ...]
    _session: "JMAPSession | None" = None
    """The session that made the request, which `paginate` asks for more."""

    @property
    def state(self) -> str:
        return self._responses.session_state

    @property
    def created_ids(self) -> dict[ID, ID] | None:
        """
        The ids of the records made by creation id, from the server's createdIds.

        A server gives them only to a request that sent createdIds (RFC 8620,
        section 3.3): see JMAPSession.execute.
        """
        return self._responses.created_ids

    @overload
    def get[V](
        self, resp_cls: type[GetResponse[V]], tag: str | None = None
    ) -> GetResponse[V] | GenericFailure | GetFailure: ...

    @overload
    def get[V](
        self, resp_cls: type[GetResponse[V]], *, index: int | None = None
    ) -> GetResponse[V] | GenericFailure | GetFailure: ...

    @overload
    def get(
        self, resp_cls: type[ChangesResponse], tag: str | None = None
    ) -> ChangesResponse | GenericFailure | ChangesFailure: ...

    @overload
    def get(
        self, resp_cls: type[ChangesResponse], *, index: int | None = None
    ) -> ChangesResponse | GenericFailure | ChangesFailure: ...

    @overload
    def get[V](
        self, resp_cls: type[SetResponse[V]], tag: str | None = None
    ) -> SetResponse[V] | GenericFailure | SetFailure: ...

    @overload
    def get[V](
        self, resp_cls: type[SetResponse[V]], *, index: int | None = None
    ) -> SetResponse[V] | GenericFailure | SetFailure: ...

    @overload
    def get[V](
        self, resp_cls: type[CopyResponse[V]], tag: str | None = None
    ) -> CopyResponse[V] | GenericFailure | CopyFailure: ...

    @overload
    def get[V](
        self, resp_cls: type[CopyResponse[V]], *, index: int | None = None
    ) -> CopyResponse[V] | GenericFailure | CopyFailure: ...

    @overload
    def get(
        self, resp_cls: type[BlobCopyResponse], tag: str | None = None
    ) -> BlobCopyResponse | GenericFailure | CopyFailure: ...

    @overload
    def get(
        self, resp_cls: type[BlobCopyResponse], *, index: int | None = None
    ) -> BlobCopyResponse | GenericFailure | CopyFailure: ...

    @overload
    def get(
        self, resp_cls: type[BlobLookupResponse], tag: str | None = None
    ) -> BlobLookupResponse | GenericFailure | BlobLookupFailure: ...

    @overload
    def get(
        self, resp_cls: type[BlobLookupResponse], *, index: int | None = None
    ) -> BlobLookupResponse | GenericFailure | BlobLookupFailure: ...

    @overload
    def get(
        self, resp_cls: type[QueryResponse], tag: str | None = None
    ) -> QueryResponse | GenericFailure | QueryFailure: ...

    @overload
    def get(
        self, resp_cls: type[QueryResponse], *, index: int | None = None
    ) -> QueryResponse | GenericFailure | QueryFailure: ...

    @overload
    def get[V](
        self, resp_cls: type[QueryChangesResponse[V]], tag: str | None = None
    ) -> QueryChangesResponse[V] | GenericFailure | QueryChangesFailure: ...

    @overload
    def get[V](
        self, resp_cls: type[QueryChangesResponse[V]], *, index: int | None = None
    ) -> QueryChangesResponse[V] | GenericFailure | QueryChangesFailure: ...

    @overload
    def get[V](
        self, resp_cls: type[PushGetResponse[V]], tag: str | None = None
    ) -> PushGetResponse[V] | GenericFailure | GetFailure: ...

    @overload
    def get[V](
        self, resp_cls: type[PushGetResponse[V]], *, index: int | None = None
    ) -> PushGetResponse[V] | GenericFailure | GetFailure: ...

    @overload
    def get[V](
        self, resp_cls: type[PushSetResponse[V]], tag: str | None = None
    ) -> PushSetResponse[V] | GenericFailure | PushSetFailure: ...

    @overload
    def get[V](
        self, resp_cls: type[PushSetResponse[V]], *, index: int | None = None
    ) -> PushSetResponse[V] | GenericFailure | PushSetFailure: ...

    @overload
    def get[R](
        self, resp_cls: type[R], tag: str | None = None
    ) -> R | GenericFailure: ...

    @overload
    def get[R](
        self, resp_cls: type[R], *, index: int | None = None
    ) -> R | GenericFailure: ...

    def get[R](
        self, resp_cls: type[R], tag: str | None = None, *, index: int | None = None
    ) -> (
        R
        | GenericFailure
        | GetFailure
        | ChangesFailure
        | SetFailure
        | CopyFailure
        | BlobLookupFailure
        | QueryFailure
        | QueryChangesFailure
        | PushSetFailure
    ):

        if tag is not None and index is not None:
            msg = "Both 'tag' and 'index' were provided, but only one is allowed."
            raise TypeError(msg)

        if index is not None:
            try:
                target_response = self._responses.method_responses[index]
            except IndexError:
                msg = (
                    f"No response found at index {index}. "
                    f"Total responses was {len(self._responses.method_responses)}."
                )
                raise IndexError(msg) from None
        elif tag is not None:
            target_response = self._invocation(self._tagged(tag).call_id)
        else:
            with_type = next(
                (call.call_id for call in self._call if call.resp_cls is resp_cls), None
            )

            if with_type is None:
                msg = (
                    "No call was expected to return with the "
                    f"response type '{resp_cls}'"
                )
                raise IndexError(msg)

            target_response = self._invocation(with_type)

        if target_response.name == "error":
            return self._failure(resp_cls, target_response)  # pyright: ignore[reportReturnType]
        return TypeAdapter(resp_cls).validate_python(target_response.data)

    @staticmethod
    def _failure(resp_cls: object, resp: Invocation) -> object:
        """
        Read the method error `resp` as one of the failures of its call.

        Those are the ones a call answering with `resp_cls` may give. An error that
        is none of them raises.
        """
        failures: object = GenericFailure
        for response_type, failure in JMAPY_VALIDATION_ERROR_MAP.items():
            # The response class of a type, GetResponse[Email], has a failure too.
            if isinstance(resp_cls, type) and issubclass(resp_cls, response_type):
                failures = GenericFailure | failure
        try:
            return TypeAdapter[object](failures).validate_python(resp)
        except ValidationError:
            raise Response._method_error(resp) from None

    @staticmethod
    def _method_error(resp: Invocation) -> JMAPYMethodError:
        error = _MethodErrorArguments.model_validate(resp.data)
        return JMAPYMethodError(error.type, resp.call_id, error.description)

    @staticmethod
    def _raise_for_error(resp: Invocation) -> None:
        if resp.name == "error":
            raise Response._method_error(resp)

    def expect_all(self) -> tuple[*Ts]:
        """
        Return the result of each call, raising the method error of any that failed.

        Each is the response with the call's id: a response the server adds to a
        call under its id (see `implicit`) is not one of them.
        """
        answers = [self._invocation(call.call_id) for call in self._call]
        for resp in answers:
            self._raise_for_error(resp)
        return tuple(
            TypeAdapter[call.resp_cls](call.resp_cls).validate_python(resp.data)
            for call, resp in zip(self._call, answers, strict=True)
        )

    def implicit[R](self, resp_cls: type[R], tag: str | None = None) -> R:
        """
        Return the response the server added to a call, read as `resp_cls`.

        A server answers some calls with a second response under the same call
        id: a /copy that destroys the originals with the /set that does it (RFC
        8620, section 5.4), and an EmailSubmission/set that updates its emails
        with the Email/set (RFC 8621, section 7.5). It is that of the call tagged
        `tag`, or else of the first call with one. JMAPYResponseError if there is
        none; JMAPYMethodError if it is an error.
        """
        calls = [self._tagged(tag)] if tag is not None else self._call
        for call in calls:
            added = self._answers(call.call_id)[1:]
            if added:
                self._raise_for_error(added[0])
                return TypeAdapter(resp_cls).validate_python(added[0].data)
        tagged = "" if tag is None else f" tagged '{tag}'"
        msg = f"The server added no response to a call{tagged} of the request."
        raise JMAPYResponseError(msg)

    async def paginate[T](
        self, data_type: type[T], tag: str | None = None, *, retries: int = 3
    ) -> AsyncGenerator[T]:
        """
        Yield every object a /get of `data_type` in the request names.

        This response gives the first page. When the server gave only part, the
        session fetches the rest, with calls made from those of the request:

        - a /get of every object (no ids) that the server cut off at its
          maxObjectsInGet, as Stalwart does, or refused as too large: the rest
          come from a /query of every object, so `data_type` must have one;
        - a /get of the ids of a /query whose page was not the last: the query goes
          on from where it stopped, a page the size it asked for at a time (never
          more than maxObjectsInGet, which is the size when it asked for none);
        - a /get of more ids than the server takes: they are fetched a few at a
          time.

        `tag` picks the /get when the request has more than one; else it is the
        first. An object found twice, as one in the cut-off page of a /get of
        every object is, comes once.

        An object made or destroyed while a /query is paged through moves its
        results, so that the next page would pass some over. Each /get says the
        state of the type's objects, so a page that says another than those
        before it shows that they changed. The query is then gone through again
        from its start, its ids alone, until a pass finds one state all the way,
        up to `retries` times; then the objects not given yet are fetched. They
        are those of that state: one destroyed since is left out, and one given
        before the change comes as it was. JMAPYPaginationError if the objects
        changed during every pass. A server that says no state for the type can't
        tell of a change, so its pages are taken as they come.
        """
        if self._session is None:
            msg = "Only the response of a session's request can fetch more pages."
            raise RuntimeError(msg)
        seen: set[object] = set()
        get_call = self._get_call(data_type, tag)
        pages = self._pages(self._session, data_type, get_call, seen, retries)
        async for page in pages:
            for item in cast("list[T]", page):
                # A /get gives every object's id, asked for or not (RFC 8620, 5.1).
                id_: object = getattr(item, "__dict__", {}).get("id")
                if isinstance(id_, str) and id_ in seen:
                    continue
                seen.add(id_)
                yield item

    async def _pages(
        self,
        session: "JMAPSession",
        data_type: type[Any],
        get_call: MethodCall,
        seen: set[object],
        retries: int,
    ) -> AsyncGenerator[list[Any]]:
        """
        Yield the objects of `get_call`, a page at a time.

        `seen` has the ids of those yielded so far, as `paginate` notes them.
        """
        batch = session.core.settings.max_objects_in_get
        watch = _Watch()
        first: QueryResponse | None = None
        if get_call.args.get("ids") is None and "#ids" not in get_call.args:
            invocation = self._invocation(get_call.call_id)
            refused = invocation.name == "error"
            page: list[Any] = []
            if not refused:
                got = self._get_result(get_call)
                watch.saw(got)
                page = got.list
            elif (error := self._method_error(invocation)).type != "requestTooLarge":
                raise error
            # A /get of every object gives at most maxObjectsInGet of them, so a
            # page that full may not be all of them.
            if not refused and len(page) < batch:
                yield page
                return
            # Before the page: an object that can't be queried can't be all here.
            query_call = _query_everything(data_type, get_call)
            yield page
        else:
            async for page in self._got(session, get_call, batch, watch):
                yield page
            found = self._query_of(get_call)
            if found is None:
                return
            query_call, first = found, self._query_result(found)
        pages = self._query_pages(session, query_call, get_call, first, batch, watch)
        async for page in pages:
            yield page
        if watch.changed:
            calls = query_call, get_call
            async for page in self._missed(session, calls, batch, seen, retries):
                yield page

    @staticmethod
    async def _missed(
        session: "JMAPSession",
        calls: tuple[MethodCall, MethodCall],
        batch: int,
        seen: set[object],
        retries: int,
    ) -> AsyncGenerator[list[Any]]:
        """
        Yield the objects of a /query that its pages passed over, as they changed.

        `calls` are the /query and the /get of its ids. The query is gone through
        again, up to `retries` times, for a pass in which they didn't change: its
        objects whose ids aren't in `seen` are the ones. JMAPYPaginationError if
        there is no such pass.
        """
        query_call, get_call = calls
        size = _page_size(query_call, batch)
        for _ in range(retries):
            ids = await Response._scan(session, query_call, get_call, size)
            if ids is None:
                continue
            missed = [object_id for object_id in ids if object_id not in seen]
            async for got in Response._fetch(session, get_call, missed, batch):
                yield got.list
            return
        raise JMAPYPaginationError(query_call.method_name, retries)

    @staticmethod
    async def _query_pages(
        session: "JMAPSession",
        query_call: MethodCall,
        get_call: MethodCall,
        first: QueryResponse | None,
        batch: int,
        watch: _Watch,
    ) -> AsyncGenerator[list[Any]]:
        """
        Yield the objects of the pages of a /query after `first`, its first page.

        With no first page, they start at the start. Each page is a request of a /query
        like `query_call` and a /get like `get_call` of the ids it gives. They stop
        at a page that says the objects changed, as `watch` has it then.
        """
        asked = cast("int | None", query_call.args.get("limit"))
        size = _page_size(query_call, batch)
        position, more = 0, True
        if first is not None:
            position, more = _after(query_call, first), _has_more(first, asked)
        while more and not watch.changed:
            # The state before the query too, when no answer has come yet: a
            # change between the query and its /get would pass for no change.
            before = [] if watch.told else [_stateless(get_call)]
            page_query = _reissue(
                query_call,
                {"position", "anchor", "anchorOffset", "limit"},
                {"position": position, "limit": size},
            )
            page_get = _reissue(
                get_call,
                {"ids", "#ids"},
                {
                    "#ids": {
                        "resultOf": page_query.call_id,
                        "name": page_query.method_name,
                        "path": "/ids",
                    }
                },
            )
            response = await session.execute(
                MethodChain[Any]([*before, page_query, page_get])
            )
            query = response._query_result(page_query)  # noqa: SLF001
            for call in before:
                watch.saw(response._get_result(call))  # noqa: SLF001
            async for page in response._got(session, page_get, batch, watch):  # noqa: SLF001
                yield page
            position, more = _after(page_query, query), _has_more(query, size)

    @staticmethod
    async def _scan(
        session: "JMAPSession", query_call: MethodCall, get_call: MethodCall, size: int
    ) -> list[ID] | None:
        """
        List the ids of every result of a /query like `query_call`, from its start.

        None if the objects changed on the way. A /get of no objects like
        `get_call` says their state after each page, and before the first too.
        """
        watch = _Watch()
        ids: list[ID] = []
        # As the query was written, so from the position or anchor it gave.
        page_query = _reissue(query_call, {"limit"}, {"limit": size})
        before = [_stateless(get_call)]
        more = True
        while more:
            after = _stateless(get_call)
            response = await session.execute(
                MethodChain[Any]([*before, page_query, after])
            )
            query = response._query_result(page_query)  # noqa: SLF001
            for call in (*before, after):
                watch.saw(response._get_result(call))  # noqa: SLF001
            if watch.changed:
                return None
            ids += query.ids
            more = _has_more(query, size)
            page_query = _reissue(
                query_call,
                {"position", "anchor", "anchorOffset", "limit"},
                {"position": _after(page_query, query), "limit": size},
            )
            # The state after one page is the state before the next.
            before = []
        return ids

    async def _got(
        self, session: "JMAPSession", get_call: MethodCall, batch: int, watch: _Watch
    ) -> AsyncGenerator[list[Any]]:
        """
        Yield the objects the /get `get_call` gave, showing `watch` their state.

        If the server refused it as too large, its ids are fetched maxObjectsInGet
        at a time instead.
        """
        invocation = self._invocation(get_call.call_id)
        if invocation.name != "error":
            got = self._get_result(get_call)
            watch.saw(got)
            yield got.list
            return
        reference = cast("dict[str, str] | None", get_call.args.get("#ids"))
        if reference is not None:
            # A /get fails when the call it takes its ids from did.
            self._raise_for_error(self._invocation(reference["resultOf"]))
        error = self._method_error(invocation)
        if error.type != "requestTooLarge":
            raise error
        if reference is None:
            ids = cast("list[ID]", get_call.args["ids"])
        else:
            data = self._invocation(reference["resultOf"]).data
            ids = cast("list[ID]", _pointer(data, reference["path"]))
        async for got in self._fetch(session, get_call, ids, batch):
            watch.saw(got)
            yield got.list

    @staticmethod
    async def _fetch(
        session: "JMAPSession", get_call: MethodCall, ids: Iterable[ID], batch: int
    ) -> AsyncGenerator[GetResponse[Any]]:
        """Yield the answers of /gets like `get_call` of `ids`, `batch` at a time."""
        for chunk in batched(ids, batch):
            call = _reissue(get_call, {"ids", "#ids"}, {"ids": list(chunk)})
            response = await session.execute(MethodChain[Any]([call]))
            yield response._get_result(call)  # noqa: SLF001

    def _get_call(self, data_type: type[Any], tag: str | None) -> MethodCall:
        name = cast("str", getattr(data_type, "__data_type_name__", data_type.__name__))
        method = f"{name}/get"
        get_call = next(
            (
                call
                for call in self._call
                if call.method_name == method and (tag is None or call.tag == tag)
            ),
            None,
        )
        if get_call is None:
            tagged = "" if tag is None else f" tagged '{tag}'"
            msg = f"The request made no {method} call{tagged}."
            raise ValueError(msg)
        return get_call

    def _query_of(self, get_call: MethodCall) -> MethodCall | None:
        """Find the /query whose ids the /get `get_call` fetches, if it has one."""
        reference = cast("dict[str, str] | None", get_call.args.get("#ids"))
        if reference is None or reference["path"] != "/ids":
            return None
        call = next(c for c in self._call if c.call_id == reference["resultOf"])
        return call if issubclass(call.resp_cls, QueryResponse) else None

    def _tagged(self, tag: str) -> MethodCall:
        call = next((call for call in self._call if call.tag == tag), None)
        if call is None:
            msg = f"No call found using the tag '{tag}'."
            raise IndexError(msg)
        return call

    def _answers(self, call_id: str) -> list[Invocation]:
        """
        Return the responses with the id `call_id`, in order.

        The first is the call's own; any after it, the server added (RFC 8620,
        section 5.4), as `implicit` reads them.
        """
        return [r for r in self._responses.method_responses if r.call_id == call_id]

    def _invocation(self, call_id: str) -> Invocation:
        """Return the call `call_id`'s own response; JMAPYResponseError if none."""
        answers = self._answers(call_id)
        if not answers:
            msg = f"The server sent no response to the call {call_id}."
            raise JMAPYResponseError(msg)
        return answers[0]

    def _get_result(self, call: MethodCall) -> GetResponse[Any]:
        """Read the result of the /get `call`, raising its method error if any."""
        invocation = self._invocation(call.call_id)
        self._raise_for_error(invocation)
        adapter = TypeAdapter[GetResponse[Any]](call.resp_cls)
        return adapter.validate_python(invocation.data)

    def _query_result(self, call: MethodCall) -> QueryResponse:
        """Read the result of the /query `call`, raising its method error if any."""
        invocation = self._invocation(call.call_id)
        self._raise_for_error(invocation)
        return TypeAdapter[QueryResponse](call.resp_cls).validate_python(
            invocation.data
        )

    def expect_first[F, *R](self: "Response[F, *R]") -> F:
        call = self._call[0]
        resp = self._invocation(call.call_id)
        self._raise_for_error(resp)
        return TypeAdapter[call.resp_cls](call.resp_cls).validate_python(resp.data)  # pyright: ignore[reportAny]
