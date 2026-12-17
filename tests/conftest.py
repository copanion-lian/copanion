"""Global pytest configuration — redirects all temp directories to ~/tmp/pytest/."""

from pathlib import Path


def pytest_configure(config):
    """Override the base temporary directory so all test output lands under ~/tmp/pytest/."""
    base = Path.home() / "tmp" / "pytest"
    base.mkdir(parents=True, exist_ok=True)
    config.option.basetemp = str(base)
