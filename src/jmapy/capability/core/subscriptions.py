# Copyright (c) 2026 Nathan Zilora
# SPDX-License-Identifier: MIT

"""
The push subscriptions a session counts on (RFC 8620, section 7.2; RFC 9749).

A verified push subscription whose pushes the program gives receive_push tells
the session of every change of its types, until it expires: the repositories of
those types then ask the server only once told of one. The session keeps those
it counts on from expiring while it runs, and stops counting on those made under
a VAPID key that the server no longer signs with.
"""

import asyncio
import datetime as dt
import logging
from collections.abc import AsyncGenerator, AsyncIterator, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, NamedTuple, cast

from pydantic import BaseModel, ValidationError

from jmapy.capability.core.listeners import Heard
from jmapy.capability.core.push import (
    VAPID_URN,
    PushGetResponse,
    PushKeyChange,
    PushSubscription,
    PushVerification,
    VapidSettings,
)
from jmapy.errors import CapabilityNotSupportedError, JMAPYPushError
from jmapy.models import ID, JMAPResponse
from jmapy.orm.base import MethodCall, MethodChain

if TYPE_CHECKING:
    from jmapy.session import JMAPSession

_logger = logging.getLogger(__name__)


class _PushPatch(BaseModel):
    """What a PushSubscription/set changes of a subscription that pushes depend on."""

    types: list[str] | None = None
    expires: dt.datetime | None = None


def _now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


@dataclass(slots=True)
class _Delivery:
    """
    A verified push subscription: the types it pushes (all if None), until when.

    And the VAPID key it was made under (RFC 9749), if the server had one.
    """

    types: frozenset[str] | None
    expires: dt.datetime | None
    key: str | None = None
    renew_at: dt.datetime | None = field(default=None, init=False)
    """When to renew it: halfway to its expiry, from when that was learned."""

    def __post_init__(self) -> None:
        self.schedule()

    def schedule(self, at_least: float = 0) -> None:
        """Renew it halfway to its expiry from now, but not in under `at_least` s."""
        now = _now()
        if self.expires is None or self.expires <= now:
            self.renew_at = None
            return
        wait = max((self.expires - now) / 2, dt.timedelta(seconds=at_least))
        self.renew_at = now + wait

    def apply(self, patch: _PushPatch | None) -> None:
        """Take the types and the expiry that `patch` sets, if it sets them."""
        if patch is None:
            return
        if "types" in patch.model_fields_set:
            self.types = None if patch.types is None else frozenset(patch.types)
        if "expires" in patch.model_fields_set:
            self.expires = patch.expires
            self.schedule()


class _Unverified(NamedTuple):
    """A subscription the session made: the VAPID key it was made under, its expiry."""

    key: str | None
    expires: dt.datetime | None


class _Created(BaseModel):
    id: ID
    expires: dt.datetime | None = None


class _PushSetResult(BaseModel):
    created: dict[ID, _Created] | None = None
    updated: dict[ID, _PushPatch | None] | None = None
    destroyed: list[ID] | None = None


def _get_delivery(
    subscription_id: ID,
) -> MethodChain[PushGetResponse[PushSubscription]]:
    """Get what decides whether, and for what, a subscription pushes."""
    return PushSubscription.get(
        [subscription_id],
        [
            PushSubscription.verification_code,
            PushSubscription.types,
            PushSubscription.expires,
        ],
    )


class Subscriptions:
    """
    The push subscriptions of a session: those it counts on, and those it made.

    It counts on one from when its verification code is set (see verify, use)
    until it expires, is destroyed, or the server's VAPID key is another than the
    one it was made under.
    """

    def __init__(self, session: "JMAPSession") -> None:
        self.session: JMAPSession = session
        self._deliveries: dict[ID, _Delivery] = {}
        """The verified subscriptions that receive_push is given the pushes of."""
        self._unverified: dict[ID, _Unverified] = {}
        """The subscriptions the session made, until they're verified."""
        self._key_watchers: list[Heard[PushKeyChange]] = []
        """The key_changes the program is iterating over."""
        self._renew: bool = True
        self._changed: asyncio.Event = asyncio.Event()
        """Set when a subscription counted on changes, for the renewals to see."""

    @property
    def renew(self) -> bool:
        """Whether those counted on are kept from expiring, while the session runs."""
        return self._renew

    @renew.setter
    def renew(self, renew: bool) -> None:
        self._renew = renew
        self._changed.set()

    @property
    def vapid_key(self) -> str | None:
        """The key the server signs what it pushes with; None if it has none."""
        try:
            return self.session.setting(VAPID_URN, VapidSettings).application_server_key
        except (CapabilityNotSupportedError, ValidationError):
            return None

    def pushes(self, type_name: str) -> bool:
        """Whether one counted on pushes the changes of `type_name` for a while yet."""
        margin = dt.timedelta(seconds=self.session.core.push_expiry_margin)
        until = _now() + margin
        return any(
            (delivery.types is None or type_name in delivery.types)
            and (delivery.expires is None or delivery.expires > until)
            for delivery in self._deliveries.values()
        )

    @asynccontextmanager
    async def running(self) -> AsyncGenerator[None]:
        """Renew those counted on as they come due, while the block lasts."""
        # A new one for each run, which may be in another event loop.
        self._changed = asyncio.Event()
        renewer = asyncio.create_task(self._renew_as_due(), name="jmapy-push-renewer")
        try:
            yield
        finally:
            _ = renewer.cancel()
            _ = await asyncio.gather(renewer, return_exceptions=True)
            # The session stops, so it finds no more key changes.
            for watcher in self._key_watchers:
                watcher.end()

    @asynccontextmanager
    async def key_changes(self) -> AsyncGenerator[AsyncIterator[PushKeyChange]]:
        """Give each PushKeyChange that check_keys finds, while the block lasts."""
        watcher = Heard[PushKeyChange]()
        self._key_watchers.append(watcher)
        try:
            yield watcher
        finally:
            self._key_watchers.remove(watcher)
            watcher.end()

    def check_keys(self) -> None:
        """
        Stop counting on subscriptions of another VAPID key than the server's.

        They're made again with the server's key (RFC 9749, section 5), so tell of
        them, by the key each was made under.
        """
        key = self.vapid_key
        made_under = {i: d.key for i, d in self._deliveries.items()} | {
            i: u.key for i, u in self._unverified.items()
        }
        stale: dict[str | None, set[ID]] = {}
        for subscription_id, old_key in made_under.items():
            if old_key != key:
                stale.setdefault(old_key, set()).add(subscription_id)
        for old_key, subscriptions in stale.items():
            for subscription_id in subscriptions:
                _ = self._unverified.pop(subscription_id, None)
                if (
                    delivery := self._deliveries.pop(subscription_id, None)
                ) is not None:
                    # Unless the event source pushes them, they're read from now on.
                    self._catch_up(delivery.types)
                    self._changed.set()
            _logger.warning(
                (
                    "The server signs pushes with another VAPID key: make push "
                    "subscriptions %s again with it, which the server destroys"
                ),
                ", ".join(sorted(subscriptions)),
            )
            change = PushKeyChange(old_key, key, frozenset(subscriptions))
            for watcher in self._key_watchers:
                watcher.give(change)

    async def verify(self, message: PushVerification) -> None:
        """
        Answer `message` by setting its code on its subscription, and count on it.

        The server needs the code before it pushes anything else there.
        JMAPYPushError if it refuses it.
        """
        subscription = message.push_subscription_id
        response = await self.session.execute(
            PushSubscription.set(
                update={
                    subscription: {
                        PushSubscription.verification_code: message.verification_code
                    }
                }
            ).then(_get_delivery(subscription))
        )
        updated, listed = response.expect_all()
        refused = (updated.not_updated or {}).get(subscription)
        if refused is not None:
            msg = (
                f"The server refused the code of push subscription {subscription}: "
                f"{refused.type}"
            )
            raise JMAPYPushError(msg)
        _ = self._count_on(listed, subscription)

    async def use(self, subscription_id: ID) -> bool:
        """
        Count on the subscription `subscription_id`, if the server has it verified.

        Return False, counting on nothing, if it hasn't.
        """
        response = await self.session.execute(_get_delivery(subscription_id))
        return self._count_on(response.expect_first(), subscription_id)

    def _count_on(
        self, listed: PushGetResponse[PushSubscription], subscription_id: ID
    ) -> bool:
        """Count on the subscription `subscription_id` in `listed` if it's verified."""
        self._changed.set()
        found = next((s for s in listed.list if s.id == subscription_id), None)
        if found is None or found.verification_code is None:
            _ = self._deliveries.pop(subscription_id, None)
            return False
        types = None if found.types is None else frozenset(found.types)
        # Under the key it was made under, if the session made it; or else, as one
        # made before is, the server's now.
        made = self._unverified.pop(subscription_id, None)
        key = self.vapid_key if made is None else made.key
        self._deliveries[subscription_id] = _Delivery(types, found.expires, key)
        # The server pushed nothing here before: changes until now went unheard.
        self._catch_up(types)
        return True

    def _catch_up(self, types: frozenset[str] | None) -> None:
        """Have the repositories of `types`, or of every type, catch up."""
        for repository in self.session.repositories():
            if types is None or repository.type_name in types:
                repository.mark_stale()

    def note(
        self,
        calls: Iterable[MethodCall],
        response: JMAPResponse,
        vapid_key: str | None,
    ) -> None:
        """
        Note what a request did to the push subscriptions, sent under `vapid_key`.

        One it destroyed counts no more. One whose types or expiry it changed
        counts for the new ones; one it changed in a way that can't be read counts
        no more, as it may push anything. One it made is noted as made under
        `vapid_key`, the server's VAPID key as the request was sent, so that it is
        made again if the server has another (see check_keys).
        """
        results = {
            result.call_id: result.data
            for result in response.method_responses
            if result.name == "PushSubscription/set"
        }
        noted = False
        for call in calls:
            if call.method_name == "PushSubscription/set" and call.call_id in results:
                self._note_set(call.args, results[call.call_id], vapid_key)
                noted = True
        if noted:
            # Should the key have changed as the request went (RFC 9749, section 5).
            self.check_keys()

    def _note_set(
        self, args: dict[str, Any], data: dict[str, Any], vapid_key: str | None
    ) -> None:
        self._changed.set()
        try:
            result = _PushSetResult.model_validate(data)
        except ValidationError:
            # It may have changed any of them.
            self._deliveries.clear()
            self._unverified.clear()
            return

        now = _now()
        self._unverified = {
            i: made
            for i, made in self._unverified.items()
            if made.expires is None or made.expires > now
        }

        for created in (result.created or {}).values():
            self._unverified[created.id] = _Unverified(vapid_key, created.expires)

        for subscription_id in result.destroyed or []:
            _ = self._deliveries.pop(subscription_id, None)
            _ = self._unverified.pop(subscription_id, None)

        asked_for = cast("object", args.get("update"))

        for subscription_id, changed in (result.updated or {}).items():
            if (delivery := self._deliveries.get(subscription_id)) is None:
                continue
            patch = (
                cast("dict[str, object]", asked_for).get(subscription_id)
                if isinstance(asked_for, dict)
                else None
            )
            try:
                asked = _PushPatch.model_validate(patch)
            except ValidationError:
                del self._deliveries[subscription_id]
                continue

            old_types = delivery.types
            # What the program asked for, then what the server made of it instead.
            delivery.apply(asked)
            delivery.apply(changed)
            if delivery.types != old_types:
                self._catch_up(delivery.types)

    async def _renew_as_due(self) -> None:
        """Renew the subscriptions counted on as they come due, forever."""
        while True:
            self._changed.clear()
            due = self._next_renewal()
            wait = None if due is None else max(0.0, (due - _now()).total_seconds())
            try:
                async with asyncio.timeout(wait):
                    _ = await self._changed.wait()
            except TimeoutError:
                await self._renew_those(self._due_renewals())

    def _next_renewal(self) -> dt.datetime | None:
        if not self._renew:
            return None
        return min(
            (d.renew_at for d in self._deliveries.values() if d.renew_at is not None),
            default=None,
        )

    def _due_renewals(self) -> dict[ID, dt.datetime]:
        """Return the subscriptions due a renewal, with the expiry each has now."""
        now = _now()
        due: dict[ID, dt.datetime] = {}
        for subscription_id, delivery in self._deliveries.items():
            if delivery.renew_at is None or delivery.renew_at > now:
                continue
            if delivery.expires is None or delivery.expires <= now:
                # Too late: the server may have destroyed it already.
                delivery.renew_at = None
            else:
                due[subscription_id] = delivery.expires
        return due

    async def _renew_those(self, due: dict[ID, dt.datetime]) -> None:
        """Ask the server to keep the subscriptions `due` longer."""
        if not due:
            return
        core = self.session.core
        until = _now() + dt.timedelta(seconds=core.push_renew_for)
        try:
            response = await self.session.execute(
                PushSubscription.set(
                    update={i: {PushSubscription.expires: until} for i in due}
                )
            )
            result = response.expect_first()
        except Exception as error:  # noqa: BLE001  # tried again, as the task goes on
            _logger.warning(
                "Couldn't renew the push subscriptions %s, trying again later: %r",
                ", ".join(due),
                error,
            )
            for delivery in (self._deliveries[i] for i in due if i in self._deliveries):
                delivery.schedule(core.push_retry_delay)
            return
        refusals = result.not_updated or {}
        # Those not destroyed meanwhile: the request noted the new expiry of each.
        renewed = {i: self._deliveries[i] for i in due if i in self._deliveries}
        for subscription_id, delivery in renewed.items():
            refused = refusals.get(subscription_id)
            if refused is not None and refused.type == "notFound":
                _logger.warning(
                    "Push subscription %s is gone: it pushes nothing more",
                    subscription_id,
                )
                del self._deliveries[subscription_id]
            elif refused is not None:
                _logger.warning(
                    (
                        "The server refused to renew push subscription %s (%s): "
                        "make another before it expires at %s"
                    ),
                    subscription_id,
                    refused.type,
                    delivery.expires,
                )
                delivery.renew_at = None
            elif (
                delivery.expires is not None
                and delivery.expires <= due[subscription_id]
            ):
                _logger.warning(
                    (
                        "The server won't keep push subscription %s longer: make "
                        "another before it expires at %s"
                    ),
                    subscription_id,
                    delivery.expires,
                )
                delivery.renew_at = None
