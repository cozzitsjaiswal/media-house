"""Test package.

Mirrors the per-test rate-limit reset that ``conftest.py`` performs for pytest,
so ``python -m unittest discover`` (documented in README) does not accumulate
rate-limit counters across test cases.
"""

try:
    import unittest

    from media_house_api import main as _api_main

    _original_start_test = unittest.TestResult.startTest

    def _resetting_start_test(self, test):
        _api_main._reset_rate_limit_counts()
        return _original_start_test(self, test)

    unittest.TestResult.startTest = _resetting_start_test
except Exception:
    pass
