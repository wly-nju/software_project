"""Explicit first-schema installation; never drop or silently alter existing tables."""

from dataclasses import dataclass
from hashlib import sha256

from sqlalchemy import Column, Engine, Integer, String, inspect, select
from sqlalchemy.dialects.mysql import dialect as mysql_dialect
from sqlalchemy.schema import CreateIndex, CreateTable

from ticketing.domain.common import utc_now
from ticketing.infrastructure.tables import METADATA
from ticketing.infrastructure.tables.base import UTCDateTime, make_table

SCHEMA_VERSION = 4
REVISION_4_TABLES = {"user_profiles"}
REVISION_2_TABLES = {"notifications", "payment_results", "refunds", "security_bindings"}
REVISION_3_TABLES = {
    "wait_entries",
    "event_details",
    "event_media",
    "session_policies",
    "change_requests",
    "cancellation_requests",
    "refund_batches",
    "cancelled_tickets",
    "refund_cases",
    "refund_results",
    "transfers",
    "ticket_origins",
    "checkins",
    "absences",
    "corrections",
    "offline_bundles",
    "offline_events",
    "reminder_subscriptions",
    "notification_deliveries",
}
REVISION_1_SIGNATURE = "d1bc804e34d7356041622e28d1f9661d32fba8461897198ed486db4df644535d"
REVISION_2_SIGNATURE = "166ba6299187ef2d5e8a1168229269f7d7d0ccdb212e7c37a87a1c2f36fee138"
REVISION_3_SIGNATURE = "c701b2be4b88cb1fc0b26be2e3fb8ce7e563a6ade1de547bf6535ae2c86dc3e1"
SCHEMA_REVISIONS = make_table(
    "schema_revisions",
    Column("revision", Integer, primary_key=True),
    Column("signature", String(64), nullable=False),
    Column("installed_at", UTCDateTime(), nullable=False, default=utc_now),
)


class SchemaConflict(RuntimeError):
    """The existing database needs inspection or a future explicit migration."""


@dataclass(frozen=True)
class SchemaStatus:
    """A version marker and table inventory, not a comprehensive drift audit."""

    initialized: bool
    revision: int | None
    tables: tuple[str, ...]
    missing_tables: tuple[str, ...]
    signature_matches: bool


def mysql_ddl(*, revision: int = SCHEMA_VERSION) -> str:
    """Render reviewable SQL from the same metadata used by schema-init."""
    statements = []
    for table in METADATA.sorted_tables:
        if revision < 4 and table.name in REVISION_4_TABLES:
            continue
        if revision < 3 and table.name in REVISION_3_TABLES:
            continue
        if revision == 1 and table.name in REVISION_2_TABLES:
            continue
        statements.append(str(CreateTable(table).compile(dialect=mysql_dialect())).strip() + ";")
        for index in sorted(table.indexes, key=lambda item: item.name):
            statements.append(str(CreateIndex(index).compile(dialect=mysql_dialect())) + ";")
    return "\n\n".join(statements) + "\n"


def schema_signature(*, revision: int = SCHEMA_VERSION) -> str:
    """Bind the marker to a reproducible foundation definition."""
    return sha256(mysql_ddl(revision=revision).encode("utf-8")).hexdigest()


def inspect_schema(engine: Engine) -> SchemaStatus:
    """Read only; initializing a database requires the separate command."""
    with engine.connect() as connection:
        tables = tuple(sorted(inspect(connection).get_table_names()))
        missing = tuple(sorted(set(METADATA.tables) - set(tables)))
        revision = None
        matches = False
        if "schema_revisions" in tables:
            row = connection.execute(
                select(SCHEMA_REVISIONS).order_by(SCHEMA_REVISIONS.c.revision.desc())
            ).first()
            if row is not None:
                revision = row.revision
                matches = row.signature == schema_signature()
        return SchemaStatus(
            not missing and matches and revision == SCHEMA_VERSION,
            revision,
            tables,
            missing,
            matches,
        )


def initialize_schema(engine: Engine) -> SchemaStatus:
    """Install into an empty MySQL 8 database; matching versions are a no-op.

    MySQL DDL auto-commits. A partial failure must be inspected manually, never
    disguised as a rolled-back installation or repaired by deleting user tables.
    """
    current = inspect_schema(engine)
    if current.initialized:
        return current
    if current.tables:
        raise SchemaConflict("库内已有未匹配版本的表，请检查或编写迁移；不会自动覆盖或删除。")
    with engine.begin() as connection:
        if connection.dialect.name != "mysql":
            raise SchemaConflict("本阶段建表仅支持经过验证的MySQL 8环境。")
        if connection.dialect.server_version_info < (8, 0, 16):
            raise SchemaConflict("需要MySQL 8.0.16及以上以执行CHECK约束。")
        METADATA.create_all(connection)
        connection.execute(
            SCHEMA_REVISIONS.insert().values(
                revision=SCHEMA_VERSION,
                signature=schema_signature(),
            )
        )
    return inspect_schema(engine)


def upgrade_schema(engine: Engine) -> SchemaStatus:
    """Append known missing tables, preserving the original structure and all records."""
    status = inspect_schema(engine)
    if status.initialized:
        return status
    if not status.tables:
        return initialize_schema(engine)
    known = {1: REVISION_1_SIGNATURE, 2: REVISION_2_SIGNATURE, 3: REVISION_3_SIGNATURE}
    if (
        status.revision not in known
        or schema_signature(revision=status.revision) != known[status.revision]
    ):
        raise SchemaConflict("只支持从已核验的revision 1至3升级，请先检查结构及迁移历史。")
    new_names = (
        REVISION_4_TABLES
        | (REVISION_3_TABLES if status.revision < 3 else set())
        | (REVISION_2_TABLES if status.revision == 1 else set())
    )
    expected_old = set(METADATA.tables) - new_names
    if not expected_old.issubset(status.tables) or set(status.tables) - set(METADATA.tables):
        raise SchemaConflict("原基础表不完整或存在未知表，不自动覆盖。")
    with engine.begin() as connection:
        marker = connection.execute(
            select(SCHEMA_REVISIONS)
            .where(SCHEMA_REVISIONS.c.revision == status.revision)
            .with_for_update()
        ).one()
        if marker.signature != known[status.revision]:
            raise SchemaConflict("原始结构版本摘要不匹配，停止升级。")
        new_tables = [table for table in METADATA.sorted_tables if table.name in new_names]
        # MySQL DDL auto-commits. create_all permits retrying missing additive tables,
        # but does not alter existing tables or claim to detect arbitrary schema drift.
        METADATA.create_all(connection, tables=new_tables)
        if status.revision == 1:
            connection.execute(
                SCHEMA_REVISIONS.insert().values(
                    revision=2,
                    signature=REVISION_2_SIGNATURE,
                )
            )
        if status.revision < 3:
            connection.execute(
                SCHEMA_REVISIONS.insert().values(
                    revision=3,
                    signature=REVISION_3_SIGNATURE,
                )
            )
        connection.execute(
            SCHEMA_REVISIONS.insert().values(
                revision=SCHEMA_VERSION,
                signature=schema_signature(),
            )
        )
    return inspect_schema(engine)
