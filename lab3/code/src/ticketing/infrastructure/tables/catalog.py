"""Catalog tables preserve event/session/region relationships."""

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Column,
    ForeignKey,
    ForeignKeyConstraint,
    Integer,
    JSON,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)

from ticketing.domain.catalog import EventStatus, SalesStatus
from ticketing.infrastructure.tables.base import (
    UTCDateTime,
    enum_column,
    make_table,
    record_columns,
)

EVENTS = make_table(
    "events",
    *record_columns(),
    Column("owner_user_id", String(36), ForeignKey("users.id"), nullable=False),
    Column("name", Text, nullable=False),
    Column("category", String(128), nullable=False),
    Column("description", Text, nullable=False, default=""),
    enum_column("status", EventStatus, "events", default=EventStatus.DRAFT),
    Column("publish_at", UTCDateTime()),
)

SESSIONS = make_table(
    "sessions",
    *record_columns(),
    Column("event_id", String(36), ForeignKey("events.id"), nullable=False, index=True),
    Column("city", String(128), nullable=False),
    Column("venue", Text, nullable=False),
    Column("starts_at", UTCDateTime(), nullable=False),
    Column("ends_at", UTCDateTime(), nullable=False),
    Column("sales_opens_at", UTCDateTime(), nullable=False),
    Column("sales_closes_at", UTCDateTime(), nullable=False),
    Column("capacity", Integer, nullable=False),
    enum_column("sales_status", SalesStatus, "sessions", default=SalesStatus.SCHEDULED),
    Column("waitlist_enabled", Boolean, nullable=False, default=False),
    Column("transfer_enabled", Boolean, nullable=False, default=False),
    CheckConstraint("capacity >= 0", name="ck_sessions_capacity"),
    CheckConstraint("starts_at < ends_at", name="ck_sessions_times"),
    CheckConstraint("sales_opens_at < sales_closes_at", name="ck_sessions_sales_times"),
)

SESSION_ZONES = make_table(
    "session_zones",
    *record_columns(),
    Column("session_id", String(36), ForeignKey("sessions.id"), nullable=False),
    Column("name", String(128), nullable=False),
    Column("capacity", Integer, nullable=False),
    CheckConstraint("capacity >= 0", name="ck_zones_capacity"),
    UniqueConstraint("id", "session_id", name="uq_zones_session"),
    UniqueConstraint("session_id", "name", name="uq_zones_name"),
)

TICKET_TYPES = make_table(
    "ticket_types",
    *record_columns(),
    Column("session_id", String(36), ForeignKey("sessions.id"), nullable=False),
    Column("zone_id", String(36)),
    Column("name", String(128), nullable=False),
    Column("capacity", Integer, nullable=False),
    Column("price", Numeric(18, 6), nullable=False),
    Column("enabled", Boolean, nullable=False, default=True),
    Column("rules", JSON, nullable=False),
    ForeignKeyConstraint(
        ["zone_id", "session_id"], ["session_zones.id", "session_zones.session_id"]
    ),
    UniqueConstraint("id", "session_id", name="uq_types_session"),
    CheckConstraint("capacity >= 0", name="ck_types_capacity"),
    CheckConstraint("price >= 0", name="ck_types_price"),
)

SESSION_SEATS = make_table(
    "session_seats",
    *record_columns(),
    Column("session_id", String(36), ForeignKey("sessions.id"), nullable=False),
    Column("zone_id", String(36), nullable=False),
    Column("label", String(128), nullable=False),
    ForeignKeyConstraint(
        ["zone_id", "session_id"], ["session_zones.id", "session_zones.session_id"]
    ),
    UniqueConstraint("id", "session_id", name="uq_seats_session"),
    UniqueConstraint("session_id", "zone_id", "label", name="uq_seats_label"),
)
