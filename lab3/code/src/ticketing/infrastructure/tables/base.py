"""Shared SQLAlchemy Core metadata and explicit UTC persistence."""

from datetime import datetime, timezone
from enum import StrEnum
from uuid import uuid4

from sqlalchemy import Column, DateTime, Enum, Integer, MetaData, String, Table
from sqlalchemy.dialects.mysql import DATETIME
from sqlalchemy.engine import Dialect
from sqlalchemy.types import TypeDecorator

from ticketing.domain.common import require_aware, utc_now

METADATA = MetaData(
    naming_convention={
        "ix": "ix_%(table_name)s_%(column_0_name)s",
        "uq": "uq_%(table_name)s_%(column_0_name)s",
        "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
        "pk": "pk_%(table_name)s",
    }
)


# SQLAlchemy implements literal handling through impl; extending TypeDecorator is required.
class UTCDateTime(TypeDecorator):  # pylint: disable=abstract-method,too-many-ancestors
    """MySQL stores naive UTC; domain objects always receive aware UTC values."""

    impl = DateTime().with_variant(DATETIME(fsp=6), "mysql")
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        """Never let a machine's local timezone determine persisted time."""
        del dialect
        if value is None:
            return None
        require_aware(value)
        return value.astimezone(timezone.utc).replace(tzinfo=None)

    def process_result_value(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        """Restore the timezone that MySQL's DATETIME cannot represent."""
        del dialect
        return value.replace(tzinfo=timezone.utc) if value is not None else None


def record_columns() -> list[Column]:
    """Fresh columns for UUID records; timestamps and version support later writes."""
    return [
        Column("id", String(36), primary_key=True, default=lambda: str(uuid4())),
        Column("created_at", UTCDateTime(), nullable=False, default=utc_now),
        Column("updated_at", UTCDateTime(), nullable=False, default=utc_now, onupdate=utc_now),
        Column("version", Integer, nullable=False, default=1),
    ]


def enum_column(name: str, kind: type[StrEnum], table_name: str, **kwargs) -> Column:
    """Named CHECK constraints remain unique across MySQL tables."""
    return Column(
        name,
        Enum(
            kind,
            native_enum=False,
            create_constraint=True,
            validate_strings=True,
            values_callable=lambda enum: [item.value for item in enum],
            name=f"ck_{table_name}_{name}",
        ),
        nullable=False,
        **kwargs,
    )


def make_table(name: str, *items) -> Table:
    """Use transactional tables with deterministic, case-sensitive identifiers."""
    return Table(
        name,
        METADATA,
        *items,
        mysql_engine="InnoDB",
        mysql_charset="utf8mb4",
        mysql_collate="utf8mb4_bin",
    )
