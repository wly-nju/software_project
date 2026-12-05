"""MySQL integration is explicit; fixture records are rolled back, never committed."""

from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import pytest

from ticketing.domain.access import AccountKind
from ticketing.domain.catalog import EventStatus, SalesStatus
from ticketing.domain.orders import OrderState
from ticketing.infrastructure.config import load_database_settings
from ticketing.infrastructure.database import create_database_engine
from ticketing.infrastructure.schema import inspect_schema
from ticketing.infrastructure.tables import (
    EVENTS,
    IDENTITIES,
    ORDERS,
    SESSION_SEATS,
    SESSION_ZONES,
    SESSIONS,
    TICKET_TYPES,
    USERS,
)


def pytest_addoption(parser) -> None:
    """Do not connect to a database during the default unit-test run."""
    parser.addoption("--mysql", action="store_true", help="测试已初始化的专用MySQL实验库")
    parser.addoption(
        "--mysql-race", action="store_true", help="并发测试：临时提交合成数据并定向清理"
    )


def pytest_collection_modifyitems(config, items) -> None:
    """Opted-in connection or setup errors must fail, rather than masquerade as skips."""
    if not config.getoption("--mysql"):
        for item in items:
            if item.get_closest_marker("mysql"):
                item.add_marker(pytest.mark.skip(reason="需要--mysql及已初始化的本地实验库"))
    if not config.getoption("--mysql-race"):
        for item in items:
            if item.get_closest_marker("mysql_race"):
                item.add_marker(pytest.mark.skip(reason="并发合成数据验证需显式--mysql-race"))


@pytest.fixture(name="mysql_engine", scope="session")
def mysql_engine_fixture():
    """Reuse bounded connections; do not run DDL or drop objects in test fixtures."""
    settings = load_database_settings(Path(__file__).resolve().parents[1] / "config.local.toml")
    engine = create_database_engine(settings)
    try:
        if not inspect_schema(engine).initialized:
            raise pytest.UsageError("请先执行python -m ticketing schema-init。")
        yield engine
    finally:
        engine.dispose()


@pytest.fixture(name="mysql_db")
def mysql_db_fixture(mysql_engine):
    """Rollback each case, so existing course data is preserved."""
    with mysql_engine.connect() as connection:
        transaction = connection.begin()
        try:
            yield connection
        finally:
            transaction.rollback()


@pytest.fixture(name="mysql_seed")
def mysql_seed_fixture(mysql_db):
    """Use only synthetic records and opaque fixture bytes, never actual identity data."""
    keys = (
        "user",
        "admin",
        "event",
        "session",
        "other_session",
        "zone",
        "other_zone",
        "type",
        "other_type",
        "seat",
        "other_seat",
        "order",
        "other_order",
    )
    data = {key: str(uuid4()) for key in keys}
    data["identities"] = [sha256(uuid4().bytes).hexdigest() for _ in range(3)]
    for key, kind in (("user", AccountKind.ORDINARY), ("admin", AccountKind.ADMINISTRATOR)):
        mysql_db.execute(
            USERS.insert().values(
                id=data[key],
                username="fixture_" + data[key],
                password_hash="synthetic-not-a-login",
                account_kind=kind,
            )
        )
    mysql_db.execute(
        EVENTS.insert().values(
            id=data["event"],
            owner_user_id=data["user"],
            name="事务回滚测试活动",
            category="测试",
            status=EventStatus.DRAFT,
        )
    )
    now = datetime(2026, 12, 5, tzinfo=timezone.utc)
    for prefix in ("", "other_"):
        mysql_db.execute(
            SESSIONS.insert().values(
                id=data[prefix + "session"],
                event_id=data["event"],
                city="测试城市",
                venue="测试场地",
                starts_at=now,
                ends_at=now + timedelta(hours=2),
                sales_opens_at=now - timedelta(days=2),
                sales_closes_at=now - timedelta(days=1),
                capacity=3,
                sales_status=SalesStatus.OPEN,
            )
        )
        mysql_db.execute(
            SESSION_ZONES.insert().values(
                id=data[prefix + "zone"],
                session_id=data[prefix + "session"],
                name="A区",
                capacity=3,
            )
        )
        mysql_db.execute(
            TICKET_TYPES.insert().values(
                id=data[prefix + "type"],
                session_id=data[prefix + "session"],
                zone_id=data[prefix + "zone"],
                name="测试票",
                capacity=3,
                price="10.00",
                rules={"fixture": True},
            )
        )
        mysql_db.execute(
            SESSION_SEATS.insert().values(
                id=data[prefix + "seat"],
                session_id=data[prefix + "session"],
                zone_id=data[prefix + "zone"],
                label="A01",
            )
        )
        mysql_db.execute(
            ORDERS.insert().values(
                id=data[prefix + "order"],
                request_id=str(uuid4()),
                payload_digest="b" * 64,
                buyer_user_id=data["user"],
                session_id=data[prefix + "session"],
                state=OrderState.CONFIRMED,
                total_amount="10.00",
            )
        )
    for identity_key in data["identities"]:
        mysql_db.execute(
            IDENTITIES.insert().values(
                identity_key=identity_key,
                display_name="测试观演人",
                encrypted_id=b"synthetic-no-real-pii",
                encrypted_phone=b"synthetic-no-real-pii",
            )
        )
    return data
