"""Collect deterministic environment facts for setup verification."""

from importlib import metadata
import platform
import sys


def environment_report() -> dict[str, object]:
    """Report runtime and dependencies without reading database credentials."""
    packages: dict[str, str | None] = {}
    for name in ("SQLAlchemy", "PyMySQL", "pytest", "pylint", "build"):
        try:
            packages[name] = metadata.version(name)
        except metadata.PackageNotFoundError:
            packages[name] = None
    return {
        "python": platform.python_version(),
        "python_supported": sys.version_info >= (3, 11),
        "platform": platform.system(),
        "packages": packages,
        "stage": "工程骨架，业务功能尚未实现",
    }
