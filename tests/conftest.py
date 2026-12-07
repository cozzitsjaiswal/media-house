"""Shared pytest fixtures for the Media House API test suite."""

import pytest


@pytest.fixture(autouse=True)
def _reset_rate_limit_state():
    """Reset rate-limit counters before every test so limits do not accumulate."""
    try:
        from media_house_api.main import _reset_rate_limit_counts

        _reset_rate_limit_counts()
    except ImportError:
        pass
    yield
