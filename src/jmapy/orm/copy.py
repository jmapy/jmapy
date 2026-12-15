# Copyright (c) 2026 Nathan Zilora
# SPDX-License-Identifier: MIT

# pyright: reportUnannotatedClassAttribute=false
from typing import Any, Self

from jmapy.models import ID
from jmapy.orm.base import Reference

from .base import (
    DictReference,
    MethodCall,
    MethodChain,
    MethodResponse,
    NullDictReference,
    NullReference,
    _DataType,  # pyright: ignore[reportPrivateUsage]
    bind_arg,
)
from .set import SetError


class CopyResponse[T](_DataType):
    from_account_id = Reference[Self, ID](ID)
    account_id = Reference[Self, ID](ID)
    old_state = NullReference[Self, str](str)
    new_state = Reference[Self, str](str)
    created = NullDictReference[Self, ID, T](ID, T)
    not_created = NullDictReference[Self, ID, SetError](ID, SetError)


class BlobCopyResponse(_DataType):
    """The answer to a Blob/copy (RFC 8620, section 6.3)."""

    from_account_id = Reference[Self, ID](ID)
    account_id = Reference[Self, ID](ID)
    copied = NullDictReference[Self, ID, ID](ID, ID, default=None)
    """The id each blob copied has in `account_id`, by its id in the other."""
    not_copied = NullDictReference[Self, ID, SetError](ID, SetError, default=None)


class CopyableData(MethodResponse):
    @classmethod
    # Not Self: pyright, checking an override, reads a Self inside MethodChain[...]
    # as this class, and refuses every subclass's.
    def copy[T: CopyableData](  # noqa: PYI019
        cls: type[T],
        from_account_id: ID | Reference[Any, ID],
        account_id: ID | Reference[Any, ID],
        create: dict[ID, T] | DictReference[T, ID, T],
        if_from_in_state: str | Reference[Any, str] | None = None,
        if_in_state: str | Reference[Any, str] | None = None,
        on_success_destroy_original: bool | Reference[Any, bool] | None = None,
        destroy_from_if_in_state: str | Reference[Any, str] | None = None,
    ) -> "MethodChain[CopyResponse[T]]":
        """
        Copy objects from the account `from_account_id` into `account_id`.

        With `on_success_destroy_original`, the server then destroys those it
        copied with a /set of its own, whose result is
        `response.implicit(SetResponse[...])` (RFC 8620, section 5.4).
        """
        model_name = getattr(cls, "__data_type_name__", cls.__name__)

        return MethodChain(
            [
                MethodCall(
                    f"{model_name}/copy",
                    {
                        **bind_arg("fromAccountId", from_account_id),
                        **bind_arg("ifFromInState", if_from_in_state),
                        **bind_arg("accountId", account_id),
                        **bind_arg("ifInState", if_in_state),
                        **bind_arg("create", create),
                        **bind_arg(
                            "onSuccessDestroyOriginal", on_success_destroy_original
                        ),
                        **bind_arg("destroyFromIfInState", destroy_from_if_in_state),
                    },
                    cls.__new_call_id__(),
                    CopyResponse[cls],
                    None,
                )
            ]
        )
