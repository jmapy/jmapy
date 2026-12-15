# Copyright (c) 2026 Nathan Zilora
# SPDX-License-Identifier: MIT

import asyncio
import json

import pytest
from pydantic import TypeAdapter

from jmapy.cache import KVCache, MemoryCache
from jmapy.errors import JMAPYCacheFullError
from tests.fakes import FakeKV, Note


def note(note_id: str, title: str) -> Note:
    """Make a note as the server gives it."""
    return TypeAdapter(Note).validate_python({"id": note_id, "title": title})


def test_a_memory_cache_keeps_what_it_is_given() -> None:
    async def scenario() -> None:
        cache = MemoryCache[Note]()
        first, second = note("n1", "A"), note("n2", "B")
        assert await cache.state() is None

        await cache.update("1", [first, second])
        assert await cache.state() == "1"
        assert await cache.values() == [first, second]
        assert await cache.get("n1") is first

        # An id it never had, as the server names those made and destroyed since.
        await cache.update("2", destroy=["n1", "n9"])
        assert await cache.get("n1") is None
        assert await cache.values() == [second]

        await cache.clear()
        assert await cache.state() is None
        assert await cache.values() == []

    asyncio.run(scenario())


def test_a_memory_cache_is_dirty_while_it_has_no_state() -> None:
    async def scenario() -> None:
        cache = MemoryCache[Note]()
        assert cache.is_dirty

        # A page of a load, which isn't every object yet.
        await cache.update(None, [note("n1", "A")])
        assert cache.is_dirty
        await cache.update("1", [note("n2", "B")])
        assert not cache.is_dirty

        await cache.clear()
        assert cache.is_dirty

    asyncio.run(scenario())


def test_a_memory_cache_holds_at_most_its_limit() -> None:
    async def scenario() -> None:
        cache = MemoryCache[Note](max_items=2)
        await cache.update("1", [note("n1", "A"), note("n2", "B")])
        # Neither a changed object nor one in place of a destroyed one is more.
        await cache.update("2", [note("n1", "A2")])
        await cache.update("3", [note("n3", "C")], ["n2"])
        await cache.update("4", [note("n1", "A3")], ["n1"])

        with pytest.raises(JMAPYCacheFullError, match="at most 2 objects can't hold 3"):
            await cache.update("5", [note("n4", "D")])

        # Nothing of the refused update was kept.
        assert await cache.state() == "4"
        assert sorted(n.title for n in await cache.values()) == ["A3", "C"]

    asyncio.run(scenario())


def test_a_memory_cache_holds_ten_thousand_unless_told_otherwise() -> None:
    async def scenario() -> None:
        unlimited = MemoryCache[Note](max_items=None)
        await unlimited.update("1", [note(f"n{i}", "x") for i in range(3)])

        assert MemoryCache[Note]().max_items == 10_000
        assert len(await unlimited.values()) == 3

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "store",
    [FakeKV(), FakeKV(decode_responses=True), FakeKV(awaitable=False)],
    ids=["bytes", "str", "blocking"],
)
def test_a_kv_cache_keeps_what_it_is_given_in_the_store(store: FakeKV) -> None:
    async def scenario() -> None:
        cache = KVCache(store, Note, "app:a1:Note")
        assert await cache.state() is None
        assert await cache.get("n1") is None

        await cache.update("1", [note("n1", "A"), note("n2", "B")])
        assert await cache.state() == "1"
        assert (await cache.get("n1") or note("", "")).title == "A"
        assert sorted(n.title for n in await cache.values()) == ["A", "B"]

        await cache.update("2", [note("n3", "C")], ["n1", "n9"])
        assert await cache.get("n1") is None
        assert sorted(n.title for n in await cache.values()) == ["B", "C"]

        await cache.update(None)
        assert await cache.state() is None
        # The state is no object.
        assert sorted(n.title for n in await cache.values()) == ["B", "C"]
        await cache.clear()
        assert await cache.values() == []
        assert store.hashes == {}

    asyncio.run(scenario())


def test_a_kv_cache_is_dirty_until_a_read_finds_its_state() -> None:
    async def scenario() -> None:
        store = FakeKV()
        cache = KVCache(store, Note, "app:a1:Note")
        # Before it has asked the store.
        assert cache.is_dirty
        assert await cache.state() is None
        assert cache.is_dirty

        await cache.update(None, [note("n1", "A")])
        assert cache.is_dirty
        await cache.update("1", [note("n2", "B")])
        assert not cache.is_dirty

        # The cache of the next session, of which each read tells.
        for read in ("state", "get", "values"):
            later = KVCache(store, Note, "app:a1:Note")
            assert later.is_dirty
            _ = await (later.get("n1") if read == "get" else getattr(later, read)())
            assert not later.is_dirty

        await cache.clear()
        assert cache.is_dirty

    asyncio.run(scenario())


def test_a_kv_cache_whose_store_lost_its_objects_is_dirty() -> None:
    async def scenario() -> None:
        store = FakeKV()
        cache = KVCache(store, Note, "app:a1:Note")
        await cache.update("1", [note("n1", "A")])

        # Each read finds it, with what it asked for.
        for read in ("state", "get", "values"):
            await cache.update("1", [note("n1", "A")])
            # As a store that drops a key to make room does.
            store.hashes.clear()
            assert not cache.is_dirty
            found = await (cache.get("n1") if read == "get" else getattr(cache, read)())
            assert not found
            assert cache.is_dirty

    asyncio.run(scenario())


def test_a_kv_cache_updates_in_one_transaction() -> None:
    async def scenario() -> None:
        store = FakeKV()
        cache = KVCache(store, Note, "app:a1:Note")
        await cache.update("1", [note("n1", "A")])
        await cache.update("2", [note("n2", "B")], ["n1"])
        await cache.update("3")

        # The state with the objects, in the one key, so that neither is lost alone.
        objects = "app:a1:Note:objects"
        assert [transaction for transaction, _ in store.transactions] == [True] * 3
        assert [commands for _, commands in store.transactions] == [
            [
                ("HSET", objects, "n1", '{"id": "n1", "title": "A"}'),
                ("HSET", objects, "@state", "1"),
            ],
            [
                ("HDEL", objects, "n1"),
                ("HSET", objects, "n2", '{"id": "n2", "title": "B"}'),
                ("HSET", objects, "@state", "2"),
            ],
            [("HSET", objects, "@state", "3")],
        ]
        assert json.loads(store.hashes[objects]["n2"]) == {"id": "n2", "title": "B"}

        # No state is its field gone, with the ids.
        await cache.update(None, destroy=["n2"])
        assert store.transactions[-1] == (True, [("HDEL", objects, "n2", "@state")])
        assert store.hashes == {}

    asyncio.run(scenario())
