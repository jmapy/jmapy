# Copyright (c) 2026 Nathan Zilora
# SPDX-License-Identifier: MIT

from jmapy.orm.base import DataType, MethodCall, MethodChain, MethodResponse


class Core(DataType):
    @classmethod
    def echo[T](cls, data: dict[str, T]) -> MethodChain[dict[str, T]]:
        """Have the server answer with `data`, unchanged (RFC 8620, section 4)."""
        return MethodChain[dict[str, T]](
            [
                MethodCall(
                    "Core/echo",
                    data,
                    MethodResponse.__new_call_id__(),
                    dict[str, T],
                    None,
                )
            ]
        )
