"""Read-only MySQL health check with bounded timeouts and sanitized errors."""

from dataclasses import dataclass

from sqlalchemy import Engine, create_engine, text
from sqlalchemy.exc import SQLAlchemyError

from ticketing.infrastructure.config import DatabaseSettings


@dataclass(frozen=True)
class DatabaseHealth:
    """A successful query against the configured database."""

    server_version: str
    database_name: str


class DatabaseUnavailable(RuntimeError):
    """The configured database cannot be used."""


def create_database_engine(settings: DatabaseSettings) -> Engine:
    """Create a bounded connection pool for setup and later use cases."""
    return create_engine(
        settings.connection_url(),
        pool_pre_ping=True,
        hide_parameters=True,
        connect_args={
            "connect_timeout": settings.connect_timeout,
            "read_timeout": settings.connect_timeout,
            "write_timeout": settings.connect_timeout,
        },
    )


def check_database(settings: DatabaseSettings) -> DatabaseHealth:
    """Authenticate and run a read-only query; do not create or alter any tables."""
    engine = create_database_engine(settings)
    try:
        with engine.connect() as connection:
            row = connection.execute(text("SELECT VERSION(), DATABASE()")).one()
            return DatabaseHealth(str(row[0]), str(row[1]))
    except SQLAlchemyError as exc:
        original = getattr(exc, "orig", None)
        details = getattr(original, "args", ())
        number = details[0] if details and isinstance(details[0], int) else None
        messages = {
            1044: "数据库账号没有访问该实验库的权限。",
            1045: "数据库认证失败，请核对本地账号和密码。",
            1049: "配置的数据库不存在，请先执行初始化SQL。",
            2003: "无法连接MySQL，请检查服务、地址与端口。",
        }
        message = messages.get(number, "数据库连接失败，请检查本地配置和服务。")
        raise DatabaseUnavailable(message) from exc
    finally:
        engine.dispose()
