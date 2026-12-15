# Copyright (c) 2026 Nathan Zilora
# SPDX-License-Identifier: MIT

from typing import Any

from jmapy.orm.base import DEFAULT_ACCOUNT, MethodChain


def dump_exec[*Ts](
    test: MethodChain[*Ts],
) -> list[tuple[str, dict[str, Any], str]]:
    requests: list[tuple[str, dict[str, Any], str]] = [call[:3] for call in test.calls]
    solved_requests: list[tuple[str, dict[str, Any], str]] = []
    for name, data, call in requests:
        for key, value in data.items():  # pyright: ignore[reportAny]
            if isinstance(value, DEFAULT_ACCOUNT):
                data[key] = "x"
        solved_requests.append((name, data, call))
    return solved_requests
