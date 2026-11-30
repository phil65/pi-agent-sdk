"""Smoke test: the package imports and reports its version."""

import pi_agent_sdk


def test_package_imports() -> None:
    """The package can be imported and exposes a version string."""
    assert isinstance(pi_agent_sdk.__version__, str)
