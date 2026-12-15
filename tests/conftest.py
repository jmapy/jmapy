# Copyright (c) 2026 Nathan Zilora
# SPDX-License-Identifier: MIT

import pytest

import jmapy.capability.core.eventsource
from tests.fakes import FakeEventSources


@pytest.fixture
def sources(monkeypatch: pytest.MonkeyPatch) -> FakeEventSources:
    """Give the core capability scripted push connections instead of aiosse's."""
    fake = FakeEventSources()
    monkeypatch.setattr(jmapy.capability.core.eventsource, "EventSource", fake)
    return fake
