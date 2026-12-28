"""Settings from the shell that runs the suite must not change what a test sees."""

import pytest


@pytest.fixture(autouse=True)
def _no_source_restriction(monkeypatch):
    # A developer with FUNES_SOURCES exported would otherwise run every sync test
    # on one profile only; tests that need it set it themselves.
    monkeypatch.delenv("FUNES_SOURCES", raising=False)
