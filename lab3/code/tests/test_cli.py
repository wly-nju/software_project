"""Check setup commands and exit statuses without relying on a database account."""

import json
from pathlib import Path

from ticketing.cli import main


def test_doctor_does_not_require_database_config(capsys) -> None:
    """Environment checks must run before a local database configuration exists."""
    assert main(["doctor"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["python_supported"] is True
    assert result["packages"]["SQLAlchemy"]
    assert result["packages"]["PyMySQL"]


def test_db_check_missing_config_returns_failure(tmp_path: Path, capsys) -> None:
    """A failed setup check must not return success to automation."""
    assert main(["--config", str(tmp_path / "missing.toml"), "db-check"]) == 2
    result = json.loads(capsys.readouterr().out)
    assert result["ok"] is False
    assert "config.local.toml" in result["message"]
