# Copyright (c) 2026 Nathan Zilora
# SPDX-License-Identifier: MIT

"""
Copies of a type's objects in an account, which a session keeps current.

A Repository is what a program reads the objects from. The session tells it when
they change on the server, as a push or one of the program's own /set calls says.
It keeps them in a Cache (see jmapy.cache), which only stores them.
"""

import asyncio
from typing import TYPE_CHECKING, cast, override

from jmapy.cache import CachableDataType, Cache, MemoryCache
from jmapy.errors import JMAPYMethodError
from jmapy.models import ID

if TYPE_CHECKING:
    from jmapy.session import JMAPSession

__all__ = ["CachableDataType", "Cache", "MemoryCache", "Repository"]


_EVERY, _CREATED, _UPDATED = "jmapy-every", "jmapy-created", "jmapy-updated"
"""The tags of the /get calls a repository pages through."""


class Repository[T: CachableDataType]:
    """
    A copy of the objects of one type in one account, which reads come from.

    Before a read it catches up with the server, if the server may have changed
    since the last: when a push or a /set of the program's says so, and on every
    read while nothing pushes the type's changes: neither the event source nor a
    verified push subscription (see CoreCapability.is_pushed). Nothing pushes
    those in an account the session doesn't list, so every read of one catches
    up. The first read loads every object, a page at a time, unless the cache has
    them from before.

    A cache can lose its objects, as a store that drops data to make room does,
    and says so by being dirty (see Cache.is_dirty). A read doesn't believe a
    dirty cache: `get` asks the server for an object that isn't there, and
    `get_all` loads every object again, giving those the server gave.
    """

    def __init__(
        self,
        session: "JMAPSession",
        data_type: type[T],
        account_id: ID,
        cache: Cache[T] | None = None,
    ) -> None:
        self.session: JMAPSession = session
        self.data_type: type[T] = data_type
        self.type_name: str = cast(
            "str", getattr(data_type, "__data_type_name__", data_type.__name__)
        )
        """The type's name, as the server names it."""
        self.account_id: ID = account_id
        self.cache: Cache[T] = MemoryCache[T]() if cache is None else cache
        self.retries: int = 3
        """
        How many times a load goes through the objects again when they change
        under it, before it raises JMAPYPaginationError (see Response.paginate).
        """
        self._synced: bool = False
        """Whether it has caught up with the server once."""
        self._stale: bool = False
        """Whether the server may have changed since the last catch-up began."""
        self._lock: asyncio.Lock = asyncio.Lock()

    @property
    def need_sync(self) -> bool:
        """Whether the next read asks the server for changes first."""
        return (
            self._stale
            or not self._synced
            or not self.session.core.is_pushed(self.type_name, self.account_id)
        )

    async def get(self, object_id: ID) -> T:
        """Return the object with the id `object_id`, raising if there is none."""
        await self._sync()
        obj = await self.cache.get(object_id)
        if obj is None and self.cache.is_dirty:
            # It lost objects since it caught up, so the server is the one to ask;
            # the next read loads them again.
            self._stale = True
            response = await self.session.execute(
                self.data_type.get([object_id], account_id=self.account_id)
            )
            obj = next(iter(response.expect_first().list), None)
        if obj is None:
            msg = f"'{object_id}' does not exist in {self}"
            raise ValueError(msg)
        return obj

    async def get_all(self) -> list[T]:
        """Return every object."""
        await self._sync()
        objects = await self.cache.values()
        if not self.cache.is_dirty:
            return objects
        # It lost objects since it caught up, so those aren't all of them: the
        # server's are, which the cache takes again.
        loaded: list[T] = []
        await self._sync(into=loaded)
        return loaded

    async def refresh(self) -> None:
        """Catch up with the server now, even if nothing said that it changed."""
        await self._sync(force=True)

    async def new_state(self, state: str) -> None:
        """
        Note that the server's objects are at `state`, as a push or /set says.

        Unless the cache is at that state already, the next read catches up. A
        cache that can't say is taken to be behind, and the read finds why.
        """
        try:
            current = await self.cache.state()
        except Exception:  # noqa: BLE001  # nor fail the push or /set that told it
            current = None
        if state != current:
            self._stale = True

    def mark_stale(self) -> None:
        """Note that the server's objects may have changed unseen."""
        self._stale = True

    @override
    def __repr__(self) -> str:
        return f"<Repository of {self.type_name} in {self.account_id}>"

    async def _sync(self, *, force: bool = False, into: list[T] | None = None) -> None:
        """
        Catch up with the server, if it may have changed or `force` says to.

        With `into`, every object is loaded again instead, whatever the cache
        has, and added to it.
        """
        async with self._lock:
            # A read that waited here finds what the one before it caught up on.
            if not (force or into is not None or self.need_sync):
                return
            # Before asking: a change heard from now on may be one it misses.
            self._stale = False
            try:
                await (self._catch_up() if into is None else self._load(into))
            except BaseException:
                self._stale = True
                raise
            self._synced = True

    async def _catch_up(self) -> None:
        state = await self.cache.state()
        if state is not None:
            try:
                await self._apply_changes(state)
            except JMAPYMethodError as error:
                if error.type != "cannotCalculateChanges":
                    raise
            else:
                return
        # Never loaded, or too far behind for the server to say what changed.
        await self._load()

    async def _load(self, into: list[T] | None = None) -> None:
        """
        Load every object into the cache, at the state the server had first.

        They are added to `into` too, if given. An object can change while the
        pages come. None is passed over for that (see Response.paginate), and the
        next catch-up goes from that state, so it finds the change; a push of it
        brings that about, and with no push every read does.
        """
        account = self.account_id
        response = await self.session.execute(
            # The state of no objects: the state of a page of every object is
            # missing if the server refuses to give that many.
            self.data_type.get([], account_id=account).then(
                self.data_type.get(account_id=account).tag(_EVERY)
            )
        )
        start = response.expect_first().state
        batch = self.session.core.settings.max_objects_in_get
        await self.cache.clear()
        page: list[T] = []
        pages = response.paginate(self.data_type, _EVERY, retries=self.retries)
        async for obj in pages:
            page.append(obj)
            if into is not None:
                into.append(obj)
            if len(page) == batch:
                await self.cache.update(None, page)
                page = []
        await self.cache.update(start, page)

    async def _apply_changes(self, state: str) -> None:
        """Apply the changes since `state` to the cache, until there are no more."""
        account = self.account_id
        # As many as a /get takes, so that one fetches each kind.
        batch = self.session.core.settings.max_objects_in_get
        get = self.data_type.get
        while True:
            response = await self.session.execute(
                self.data_type.changes(state, batch, account).then(
                    lambda changes: (
                        get(changes.created, account_id=account)
                        .tag(_CREATED)
                        .then(get(changes.updated, account_id=account).tag(_UPDATED))
                    )
                )
            )
            changes = response.expect_first()
            # Paged, for a server that gives more than it was asked for.
            put = [obj async for obj in response.paginate(self.data_type, _CREATED)]
            put += [obj async for obj in response.paginate(self.data_type, _UPDATED)]
            state = changes.new_state
            await self.cache.update(state, put, changes.destroyed)
            if not changes.has_more_changes:
                return
