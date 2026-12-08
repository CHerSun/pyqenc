"""Shared fixtures and the Hypothesis profile for the whole test suite."""

# CHerSun 2026

import pytest
from hypothesis import HealthCheck, settings

from pyqenc.utils.process import lower_process_priority

_PROFILE = "pyqenc"
"""The suite's Hypothesis profile: every property test runs under it.

Wall-clock time is never asserted: the suite shares this machine with pipeline
runs, and an oversubscribed CPU suspends any example for as long as it likes.
Function-scoped fixtures (``tmp_path``, ``caplog``) serve as shared scratch
space, so their reuse across examples is not flagged. A test's own
``suppress_health_check`` list replaces this one instead of extending it.
"""
settings.register_profile(
    _PROFILE,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.function_scoped_fixture],
)
settings.load_profile(_PROFILE)


@pytest.fixture(scope="session", autouse=True)
def _lowered_process_priority() -> None:
    """Run the suite (and every child process it spawns) at below-normal priority, same as a pipeline run."""
    lower_process_priority()
