# Copyright (c) 2026 Nathan Zilora
# SPDX-License-Identifier: MIT

"""
Storage for repositories, which keep their copies of a type's objects in a Cache.

A cache only stores: its repository decides what goes in, and when. MemoryCache
keeps the objects in memory, for as long as the session. KVCache keeps them in a
key-value store such as Redis or Valkey, where the next session can catch up from
them instead of loading every object again.
"""

import json
from collections.abc import Awaitable, Iterable
from inspect import isawaitable
from typing import Protocol, Self, cast, override

from pydantic import TypeAdapter

from jmapy.errors import JMAPYCacheFullError
from jmapy.models import ID
from jmapy.orm.base import Reference, serialize_obj
from jmapy.orm.changes import ChangableData
from jmapy.orm.get import GettableData


class CachableDataType(GettableData, ChangableData):
    id: Reference[Self, str]  # pyright: ignore[reportUninitializedInstanceVariable]


class Cache[T: CachableDataType](Protocol):
    """
    Storage for a repository's objects, and the state of the server they are at.

    It keeps what its repository gives it; the repository decides what that is,
    and when. A cache that outlives its session lets a repository of the next one
    catch up from the state it kept, instead of loading every object again.
    """

    @property
    def is_dirty(self) -> bool:
        """
        Whether some objects may be missing, as its last read or update found.

        It is until an update gives it a state, and again when it finds that it
        lost what it had, as a store that drops data to make room does. It tells
        what `state` does by None, without asking again: a repository reads it
        after a `get` or `values` to learn whether to believe the answer. From a
        dirty cache, an object that isn't there may be on the server, and the
        objects that are there may not be all of them.
        """
        ...

    async def state(self) -> str | None:
        """Return the state the objects are at, or None if some may be missing."""
        ...

    async def get(self, object_id: ID) -> T | None:
        """Return the object with the id `object_id`, or None if there is none."""
        ...

    async def values(self) -> list[T]:
        """Return every object."""
        ...

    async def update(
        self, state: str | None, put: Iterable[T] = (), destroy: Iterable[ID] = ()
    ) -> None:
        """
        Store the objects `put`, drop those with the ids `destroy`, and take `state`.

        An id in `destroy` that isn't here is no error: the server names objects
        made and destroyed since the last update too (RFC 8620, section 5.2). A cache
        that can should store all three together, so that its state is never ahead
        of its objects.
        """
        ...

    async def clear(self) -> None:
        """Drop every object, and the state."""
        ...


class MemoryCache[T: CachableDataType](Cache[T]):
    """
    A cache in memory, which ends with its session.

    It holds at most `max_items` objects, or any number if None. An update that
    would take it past that raises JMAPYCacheFullError, and changes nothing.
    """

    def __init__(self, max_items: int | None = 10_000) -> None:
        self.max_items: int | None = max_items
        self._state: str | None = None
        self._objects: dict[ID, T] = {}

    @property
    @override
    def is_dirty(self) -> bool:
        return self._state is None

    @override
    async def state(self) -> str | None:
        return self._state

    @override
    async def get(self, object_id: ID) -> T | None:
        return self._objects.get(object_id)

    @override
    async def values(self) -> list[T]:
        return list(self._objects.values())

    @override
    async def update(
        self, state: str | None, put: Iterable[T] = (), destroy: Iterable[ID] = ()
    ) -> None:
        put, destroy = list(put), set(destroy)
        if self.max_items is not None:
            gone = sum(object_id in self._objects for object_id in destroy)
            new = sum(
                object_id not in self._objects or object_id in destroy
                for object_id in {obj.id for obj in put}
            )
            if (size := len(self._objects) - gone + new) > self.max_items:
                msg = (
                    f"A MemoryCache of at most {self.max_items} objects can't hold "
                    f"{size}: give it a larger max_items, or None for no limit"
                )
                raise JMAPYCacheFullError(msg)
        for object_id in destroy:
            _ = self._objects.pop(object_id, None)
        for obj in put:
            self._objects[obj.id] = obj
        self._state = state

    @override
    async def clear(self) -> None:
        self._objects.clear()
        self._state = None


class KVPipeline(Protocol):
    """The commands KVCache queues in a transaction, as KVProtocol.pipeline has."""

    def hset(self, name: str, key: str, value: str, /) -> object: ...

    def hdel(self, name: str, /, *keys: str) -> object: ...

    def execute(self) -> Awaitable[object]: ...


class KVProtocol(Protocol):
    """
    The commands of a key-value store that KVCache uses.

    The asyncio clients of redis-py (redis.asyncio.Redis) and valkey-py
    (valkey.asyncio.Valkey) have them, as clients made like them do. A command
    may answer with its result or with an awaitable of it; text may come as
    bytes or str, as the client's decode_responses has it.
    """

    def delete(self, *names: str) -> object: ...

    def hget(self, name: str, key: str, /) -> object: ...

    def hmget(self, name: str, keys: list[str], /) -> object: ...

    def hgetall(self, name: str, /) -> object: ...

    def pipeline(self, transaction: bool = True) -> KVPipeline: ...  # noqa: FBT002


async def _resolve(result: object) -> object:
    """Give a command's result, which an asyncio client gives an awaitable of."""
    return await cast("Awaitable[object]", result) if isawaitable(result) else result


def _json(obj: object) -> str:
    """Write a data object as JSON, as the server would."""
    return json.dumps(cast("object", serialize_obj(obj)))


def _text(value: object) -> str | None:
    return value.decode() if isinstance(value, bytes) else cast("str | None", value)


STATE_FIELD = "@state"
"""The field of a KVCache's hash that has the state: no id has an "@"."""


class KVCache[T: CachableDataType](Cache[T]):
    """
    A cache in a key-value store, such as Redis or Valkey, which outlasts its session.

    `client` is a client of the store, such as a redis.asyncio.Redis. The objects
    of `data_type` go, as JSON, in the hash "{prefix}:objects" by their ids, and
    the state in its field "@state". Each repository needs a prefix of its own, as
    one naming its account and type; it takes the cache to be its alone. An update
    is one transaction.

    The state is with the objects so that a store can't lose one without the
    other: a cache whose hash is gone has no state, which makes it dirty. Every
    read takes the state with what it asks for, so `is_dirty` is as that read
    found it.
    """

    def __init__(self, client: KVProtocol, data_type: type[T], prefix: str) -> None:
        self.client: KVProtocol = client
        self.data_type: type[T] = data_type
        self.objects_key: str = f"{prefix}:objects"
        self._adapter: TypeAdapter[T] = TypeAdapter(data_type)
        # Until a read finds a state.
        self._dirty: bool = True

    @property
    @override
    def is_dirty(self) -> bool:
        return self._dirty

    @override
    async def state(self) -> str | None:
        state = _text(await _resolve(self.client.hget(self.objects_key, STATE_FIELD)))
        self._dirty = state is None
        return state

    @override
    async def get(self, object_id: ID) -> T | None:
        found, state = cast(
            "list[bytes | str | None]",
            await _resolve(
                self.client.hmget(self.objects_key, [object_id, STATE_FIELD])
            ),
        )
        self._dirty = state is None
        text = _text(found)
        return None if text is None else self._adapter.validate_json(text)

    @override
    async def values(self) -> list[T]:
        found = cast(
            "dict[bytes | str, bytes | str]",
            await _resolve(self.client.hgetall(self.objects_key)),
        )
        fields = {_text(field): value for field, value in found.items()}
        self._dirty = fields.pop(STATE_FIELD, None) is None
        return [self._adapter.validate_json(item) for item in fields.values()]

    @override
    async def update(
        self, state: str | None, put: Iterable[T] = (), destroy: Iterable[ID] = ()
    ) -> None:
        transaction = self.client.pipeline(transaction=True)
        # With no state to keep, its field goes with the ids.
        destroy = [*destroy, *([STATE_FIELD] if state is None else [])]
        # It refuses no fields.
        if destroy:
            _ = transaction.hdel(self.objects_key, *destroy)
        # One field at a time: the clients type a mapping of many apart.
        for obj in put:
            _ = transaction.hset(self.objects_key, obj.id, _json(obj))
        if state is not None:
            _ = transaction.hset(self.objects_key, STATE_FIELD, state)
        _ = await transaction.execute()
        self._dirty = state is None

    @override
    async def clear(self) -> None:
        _ = await _resolve(self.client.delete(self.objects_key))
        self._dirty = True
