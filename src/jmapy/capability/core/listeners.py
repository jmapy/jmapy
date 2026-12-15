# Copyright (c) 2026 Nathan Zilora
# SPDX-License-Identifier: MIT

"""
Who hears the state changes the server pushes: the repositories, and the program.

However a StateChange comes (over the event source, the WebSocket, or a push
subscription given to receive_push), it is told to the session's repositories of
the types it names, and to each state_changes that the program iterates over.
"""

import asyncio
from typing import TYPE_CHECKING, Self, cast

from jmapy.capability.core.push import StateChange

if TYPE_CHECKING:
    from jmapy.orm.base import DataType
    from jmapy.session import JMAPSession


def type_name(data_type: "str | DataType | type[DataType]") -> str:
    """Return the name the server knows `data_type` by, a type's or an object's."""
    if isinstance(data_type, str):
        return data_type
    cls = data_type if isinstance(data_type, type) else type(data_type)
    return cast("str", getattr(cls, "__data_type_name__", cls.__name__))


class Heard[T]:
    """What is heard while a block lasts: given in order, until it ends."""

    def __init__(self) -> None:
        self._heard: asyncio.Queue[T | None] = asyncio.Queue()

    def give(self, heard: T) -> None:
        self._heard.put_nowait(heard)

    def end(self) -> None:
        """End the iteration, once what was heard before is given."""
        self._heard.put_nowait(None)

    def __aiter__(self) -> Self:
        return self

    async def __anext__(self) -> T:
        heard = await self._heard.get()
        if heard is None:
            # For any iteration after this one, too.
            self._heard.put_nowait(None)
            raise StopAsyncIteration
        return heard


class Watcher(Heard[StateChange]):
    """The changes of `types` (every type if None) heard while state_changes lasts."""

    def __init__(self, types: frozenset[str] | None) -> None:
        super().__init__()
        self.types: frozenset[str] | None = types

    def hear(self, changes: StateChange) -> None:
        """Keep the part of `changes` that is of the types watched, if any is."""
        if self.types is not None:
            changed = {
                account_id: narrowed
                for account_id, states in changes.changed.items()
                if (narrowed := {t: s for t, s in states.items() if t in self.types})
            }
            if not changed:
                return
            changes = changes.model_copy(update={"changed": changed})
        self.give(changes)


class Listeners:
    """The repositories of a session, and the watchers the program iterates over."""

    def __init__(self, session: "JMAPSession") -> None:
        self.session: JMAPSession = session
        self.own_types: set[str] = set()
        """The types the program asked to have pushed, besides (see listen_for)."""
        self._watchers: list[Watcher] = []

    def wanted(self) -> set[str]:
        """Return the types to have the server push, or {"*"} for every one."""
        if any(watcher.types is None for watcher in self._watchers):
            return {"*"}
        wanted = set(self.own_types)
        wanted.update(
            repository.type_name for repository in self.session.repositories()
        )
        for watcher in self._watchers:
            wanted.update(watcher.types or ())
        return wanted

    def watch(self, types: frozenset[str] | None) -> Watcher:
        """Return a watcher that hears the changes of `types` until unwatch."""
        watcher = Watcher(types)
        self._watchers.append(watcher)
        return watcher

    def unwatch(self, watcher: Watcher) -> None:
        """Give `watcher` no more changes, and end its iteration."""
        self._watchers.remove(watcher)
        watcher.end()

    async def heard(self, changes: StateChange) -> None:
        """
        Tell the repositories of the types that `changes` names their new state.

        Then the watchers: a read of a repository after hearing of a change gets it.
        """
        for account_id, new_states in changes.changed.items():
            for data_name, state in new_states.items():
                if repository := self.session.repository(data_name, account_id):
                    await repository.new_state(state)
        for watcher in self._watchers:
            watcher.hear(changes)

    def end(self) -> None:
        """End every watcher's iteration: the session stops, so no more come."""
        for watcher in self._watchers:
            watcher.end()
