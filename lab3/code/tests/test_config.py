"""Check invalid configuration and password handling before any MySQL connection."""

from pathlib import Path

import pytest

from ticketing.infrastructure.config import (
    ConfigurationError,
    DatabaseSettings,
    load_database_settings,
)


def test_missing_config_has_actionable_message(tmp_path: Path) -> None:
    """A missing local file should explain the expected setup action."""
    with pytest.raises(ConfigurationError, match="config.example.toml"):
        load_database_settings(tmp_path / "missing.toml")


def test_special_password_round_trips_without_appearing_in_repr(tmp_path: Path) -> None:
    """URL construction must preserve symbols and keep diagnostic representations safe."""
    path = tmp_path / "config.toml"
    password = "test@pass/with:reserved#symbols"
    path.write_text(
        '[database]\nhost="127.0.0.1"\nport=3306\nname="ticketing_test"\n'
        f'user="tester"\npassword="{password}"\n',
        encoding="utf-8",
    )
    settings = load_database_settings(path)
    assert settings.connection_url().password == password
    assert password not in repr(settings)
    assert password not in str(settings.connection_url())


@pytest.mark.parametrize("port", [0, 65536, "3306", True])
def test_invalid_port_is_rejected(port: object) -> None:
    """Reject values that could be silently converted into a wrong endpoint."""
    with pytest.raises(ConfigurationError, match="port"):
        DatabaseSettings("127.0.0.1", port, "ticketing_test", "tester", "local-test-password")


def test_placeholder_password_cannot_be_used() -> None:
    """The public example must not be accepted as a real database credential."""
    with pytest.raises(ConfigurationError, match="本地配置"):
        DatabaseSettings("127.0.0.1", 3306, "ticketing_test", "tester", "CHANGE_ME_LOCALLY")


def test_unknown_field_is_rejected_without_echoing_its_value(tmp_path: Path) -> None:
    """A typo should fail clearly instead of producing a misleading connection attempt."""
    path = tmp_path / "config.toml"
    path.write_text('[database]\npasswrod="private-test-value"\n', encoding="utf-8")
    with pytest.raises(ConfigurationError) as error:
        load_database_settings(path)
    assert "未知配置项" in str(error.value)
    assert "private-test-value" not in str(error.value)
