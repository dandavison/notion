from collections.abc import Iterator

import pytest


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_makereport(item: pytest.Item) -> Iterator:
    """Let fixtures see whether the test passed."""
    rep = yield
    assert rep is not None
    setattr(item, f"rep_{rep.when}", rep)
    return rep
