"""Read an explicit local configuration without exposing passwords."""

from dataclasses import dataclass, field
from pathlib import Path
import re
import tomllib

from sqlalchemy import URL


class ConfigurationError(ValueError):
    """Configuration is missing or invalid; messages contain no secret values."""


@dataclass(frozen=True)
class DatabaseSettings:
    """Settings for the dedicated MySQL database."""

    host: str
    port: int
    name: str
    user: str
    password: str = field(repr=False)
    connect_timeout: int = 5

    def __post_init__(self) -> None:
        """Post init."""
        if not self.host.strip() or not self.user.strip():
            raise ConfigurationError("数据库host和user不能为空。")
        if not re.fullmatch(r"[A-Za-z0-9_]+", self.name):
            raise ConfigurationError("数据库name仅允许字母、数字和下划线。")
        if (
            not isinstance(self.port, int)
            or isinstance(self.port, bool)
            or not 1 <= self.port <= 65535
        ):
            raise ConfigurationError("数据库port必须是1～65535的整数。")
        if (
            not isinstance(self.connect_timeout, int)
            or isinstance(self.connect_timeout, bool)
            or not 1 <= self.connect_timeout <= 30
        ):
            raise ConfigurationError("connect_timeout必须是1～30秒的整数。")
        if not self.password or self.password == "CHANGE_ME_LOCALLY":
            raise ConfigurationError("请在本地配置中填写实际数据库密码。")

    def connection_url(self) -> URL:
        """Build a URL safely even when the password includes @, / or other symbols."""
        return URL.create(
            "mysql+pymysql",
            username=self.user,
            password=self.password,
            host=self.host,
            port=self.port,
            database=self.name,
            query={"charset": "utf8mb4"},
        )


def load_database_settings(path: Path) -> DatabaseSettings:
    """Load TOML from the requested file; never discover unrelated credentials."""
    if not path.is_file():
        raise ConfigurationError("缺少本地配置，请复制config.example.toml为config.local.toml。")
    try:
        with path.open("rb") as stream:
            document = tomllib.load(stream)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ConfigurationError("无法读取配置，请检查文件权限和TOML格式。") from exc
    section = document.get("database")
    if not isinstance(section, dict):
        raise ConfigurationError("本地配置缺少[database]节。")
    names = {"host", "port", "name", "user", "password", "connect_timeout"}
    if set(section) - names:
        raise ConfigurationError("[database]包含未知配置项，请对照示例检查。")
    for name in ("host", "name", "user", "password"):
        if not isinstance(section.get(name), str):
            raise ConfigurationError(f"数据库{name}必须是字符串。")
    if "port" not in section:
        raise ConfigurationError("本地配置缺少数据库port。")
    return DatabaseSettings(**section)
