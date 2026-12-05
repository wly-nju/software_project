"""Accounts, scoped grants and encrypted-identity storage; REQ-002/003/035."""

from sqlalchemy import (
    CheckConstraint,
    Column,
    ForeignKey,
    ForeignKeyConstraint,
    LargeBinary,
    String,
    UniqueConstraint,
)

from ticketing.domain.access import AccountKind, Role
from ticketing.infrastructure.tables.base import enum_column, make_table, record_columns

USERS = make_table(
    "users",
    *record_columns(),
    Column("username", String(191), nullable=False, unique=True),
    Column("password_hash", String(255), nullable=False),
    enum_column("account_kind", AccountKind, "users", default=AccountKind.ORDINARY),
    UniqueConstraint("id", "account_kind", name="uq_users_kind"),
)

IDENTITIES = make_table(
    "identities",
    Column("identity_key", String(64), primary_key=True),
    Column("display_name", String(128), nullable=False),
    Column("encrypted_id", LargeBinary, nullable=False),
    Column("encrypted_phone", LargeBinary, nullable=False),
)

USER_SPECTATORS = make_table(
    "user_spectators",
    Column("user_id", String(36), ForeignKey("users.id"), primary_key=True),
    Column("identity_key", String(64), ForeignKey("identities.identity_key"), primary_key=True),
)

ROLE_GRANTS = make_table(
    "role_grants",
    *record_columns(),
    Column("user_id", String(36), nullable=False),
    Column("account_kind", String(20), nullable=False, default=AccountKind.ORDINARY.value),
    enum_column("role", Role, "role_grants"),
    Column("event_id", String(36), ForeignKey("events.id")),
    Column("session_id", String(36), ForeignKey("sessions.id")),
    ForeignKeyConstraint(["user_id", "account_kind"], ["users.id", "users.account_kind"]),
    CheckConstraint("account_kind = 'ordinary'", name="ck_grants_ordinary"),
    CheckConstraint(
        "(role = 'organizer' AND event_id IS NOT NULL AND session_id IS NULL) OR "
        "(role = 'checker' AND session_id IS NOT NULL AND event_id IS NULL)",
        name="ck_grants_scope",
    ),
    UniqueConstraint("user_id", "event_id", name="uq_grants_event"),
    UniqueConstraint("user_id", "session_id", name="uq_grants_session"),
)
