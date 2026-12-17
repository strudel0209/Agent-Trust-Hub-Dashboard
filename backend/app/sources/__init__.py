"""Data sources. LiveSources reads Azure and Microsoft 365; MockSources returns sample data with the same shapes."""
from __future__ import annotations

from ..config import settings

_mock = None


def get_sources(user):
    global _mock
    if settings.demo_mode:
        if _mock is None:
            from .mock import MockSources

            _mock = MockSources()
        return _mock
    from .live import LiveSources

    return LiveSources(user)
