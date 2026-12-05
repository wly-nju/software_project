"""Opt-in real-connection races; delete only this fixture's synthetic graph afterward."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from threading import Barrier
from uuid import uuid4

import pytest
from support_load import fingerprints as data_fingerprints
from sqlalchemy import or_, select

from ticketing.application.auth import AuthService
from ticketing.application.booking import BookingItem, BookingRequest, BookingService
from ticketing.application.context import Database
from ticketing.application.identities import IdentityService, SpectatorInput
from ticketing.application.ticket_store import TicketStore
from ticketing.domain.access import AccountKind
from ticketing.domain.catalog import EventStatus, SalesStatus
from ticketing.domain.common import StateConflict, utc_now
from ticketing.infrastructure.passwords import hash_password
from ticketing.infrastructure.privacy import Privacy, load_keys
from ticketing.infrastructure.tables import (
    ACTIVE_CLAIMS,
    AUDIT_LOGS,
    CREDENTIALS,
    EVENTS,
    IDENTITIES,
    NOTIFICATIONS,
    ORDERS,
    PAYMENT_RESULTS,
    PAYMENTS,
    REFUNDS,
    ROLE_GRANTS,
    SESSION_SEATS,
    SESSION_ZONES,
    SESSIONS,
    TICKETS,
    TICKET_TYPES,
    USERS,
    USER_SPECTATORS,
)
from ticketing.infrastructure.tables.workflows import NOTIFICATION_DELIVERIES

pytestmark = [pytest.mark.mysql, pytest.mark.mysql_race]


def seed_race(engine, mode: str, data: dict) -> None:
    """Each graph uses fresh UUIDs, unmistakable test names and no actual identity data."""
    password = "synthetic-race-only"
    password_hash = hash_password(password)
    now = utc_now()
    capacity = 2 if mode in {"same_identity", "same_seat"} else 1
    with engine.begin() as connection:
        for key in ("buyer_a", "buyer_b"):
            connection.execute(
                USERS.insert().values(
                    id=data[key],
                    username="race_" + data[key],
                    password_hash=password_hash,
                    account_kind=AccountKind.ORDINARY,
                )
            )
        connection.execute(
            EVENTS.insert().values(
                id=data["event"],
                owner_user_id=data["buyer_a"],
                name="自动化并发测试（非实际活动）",
                category="自动测试",
                status=EventStatus.PUBLISHED,
            )
        )
        for session_key, type_key in (("session", "type"), ("other_session", "other_type")):
            connection.execute(
                SESSIONS.insert().values(
                    id=data[session_key],
                    event_id=data["event"],
                    city="合成测试",
                    venue="合成场地",
                    starts_at=now + timedelta(days=2),
                    ends_at=now + timedelta(days=2, hours=2),
                    sales_opens_at=now - timedelta(hours=1),
                    sales_closes_at=now + timedelta(hours=1),
                    capacity=capacity,
                    sales_status=SalesStatus.OPEN,
                )
            )
            if mode == "same_seat" and session_key == "session":
                connection.execute(
                    SESSION_ZONES.insert().values(
                        id=data["zone"], session_id=data[session_key], name="测试区", capacity=2
                    )
                )
                connection.execute(
                    SESSION_SEATS.insert().values(
                        id=data["seat"],
                        session_id=data[session_key],
                        zone_id=data["zone"],
                        label="A01",
                    )
                )
            connection.execute(
                TICKET_TYPES.insert().values(
                    id=data[type_key],
                    session_id=data[session_key],
                    zone_id=(
                        data["zone"] if mode == "same_seat" and session_key == "session" else None
                    ),
                    name="合成测试票",
                    capacity=capacity,
                    price=Decimal("10"),
                    rules={"seat_required": mode == "same_seat" and session_key == "session"},
                )
            )


def setup_race(engine, mode: str, data: dict) -> None:
    """Bind services and linked synthetic spectators after seeding the fixture graph."""
    seed_race(engine, mode, data)
    password = "synthetic-race-only"
    auth = AuthService(Database(engine))
    privacy = Privacy(load_keys(Path(__file__).resolve().parents[1] / "security.local.toml"))
    identities = IdentityService(auth, privacy)
    sessions = [auth.login("race_" + data[key], password) for key in ("buyer_a", "buyer_b")]
    specs = [
        SpectatorInput("合成观演人" + str(index), "DEMO-" + uuid4().hex, "13800000000")
        for index in range(2)
    ]
    if mode == "same_identity":
        specs[1] = specs[0]
    for session, spec in zip(sessions, specs):
        data["identity_keys"].append(identities.add(session.token, spec))
    data.update(auth=auth, booking=BookingService(TicketStore(auth, privacy)), logins=sessions)


def cleanup_race(engine, data: dict) -> None:
    """Every deletion is scoped by fresh fixture IDs; foreign keys preserve outside references."""
    buyers = [data["buyer_a"], data["buyer_b"]]
    with engine.begin() as connection:
        orders = (
            connection.execute(
                select(ORDERS.c.id).where(
                    ORDERS.c.session_id.in_([data["session"], data["other_session"]]),
                    ORDERS.c.buyer_user_id.in_(buyers),
                )
            )
            .scalars()
            .all()
        )
        tickets = (
            connection.execute(select(TICKETS.c.id).where(TICKETS.c.order_id.in_(orders)))
            .scalars()
            .all()
        )
        payments = (
            connection.execute(select(PAYMENTS.c.id).where(PAYMENTS.c.order_id.in_(orders)))
            .scalars()
            .all()
        )
        objects = [
            *buyers,
            data["event"],
            data["session"],
            data["other_session"],
            *orders,
            *tickets,
            *payments,
        ]
        connection.execute(
            AUDIT_LOGS.delete().where(
                or_(AUDIT_LOGS.c.actor_user_id.in_(buyers), AUDIT_LOGS.c.object_id.in_(objects))
            )
        )
        connection.execute(
            NOTIFICATION_DELIVERIES.delete().where(
                NOTIFICATION_DELIVERIES.c.notification_id.in_(
                    select(NOTIFICATIONS.c.id).where(NOTIFICATIONS.c.recipient_user_id.in_(buyers))
                )
            )
        )
        connection.execute(
            NOTIFICATIONS.delete().where(NOTIFICATIONS.c.recipient_user_id.in_(buyers))
        )
        for table, clause in (
            (REFUNDS, REFUNDS.c.payment_id.in_(payments)),
            (PAYMENT_RESULTS, PAYMENT_RESULTS.c.payment_id.in_(payments)),
            (PAYMENTS, PAYMENTS.c.id.in_(payments)),
            (CREDENTIALS, CREDENTIALS.c.ticket_id.in_(tickets)),
            (ACTIVE_CLAIMS, ACTIVE_CLAIMS.c.ticket_id.in_(tickets)),
            (TICKETS, TICKETS.c.id.in_(tickets)),
            (ORDERS, ORDERS.c.id.in_(orders)),
            (SESSION_SEATS, SESSION_SEATS.c.id == data["seat"]),
            (TICKET_TYPES, TICKET_TYPES.c.id.in_([data["type"], data["other_type"]])),
            (SESSION_ZONES, SESSION_ZONES.c.id == data["zone"]),
            (ROLE_GRANTS, ROLE_GRANTS.c.user_id.in_(buyers)),
            (SESSIONS, SESSIONS.c.id.in_([data["session"], data["other_session"]])),
            (EVENTS, EVENTS.c.id == data["event"]),
            (USER_SPECTATORS, USER_SPECTATORS.c.user_id.in_(buyers)),
            (IDENTITIES, IDENTITIES.c.identity_key.in_(data["identity_keys"])),
            (USERS, USERS.c.id.in_(buyers)),
        ):
            connection.execute(table.delete().where(clause))


def run_race(data, mode, monkeypatch):
    """Start two independent transactions, synchronizing stock reads for disjoint sessions."""
    start = Barrier(2)
    if mode == "different_sessions":
        both_read = Barrier(2)
        original = data["booking"].store.current_claims

        def synchronized_claims(connection, session_id):
            rows = original(connection, session_id)
            both_read.wait(timeout=8)
            return rows

        monkeypatch.setattr(data["booking"].store, "current_claims", synchronized_claims)
    shared_request = str(uuid4())

    def worker(index):
        if mode == "same_request":
            index = 0
        alternate = mode == "different_sessions" and index
        session_id = data["other_session"] if alternate else data["session"]
        type_id = data["other_type"] if alternate else data["type"]
        request = BookingRequest(
            shared_request if mode == "same_request" else str(uuid4()),
            session_id,
            (
                BookingItem(
                    data["identity_keys"][index],
                    type_id,
                    Decimal("10"),
                    data["seat"] if mode == "same_seat" else None,
                ),
            ),
        )
        start.wait(timeout=8)
        try:
            return data["booking"].create_order(data["logins"][index].token, request)
        except StateConflict:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        return [value for value in pool.map(worker, (0, 1)) if value]


@pytest.mark.parametrize(
    "mode", ["last_place", "same_seat", "same_identity", "same_request", "different_sessions"]
)
def test_simultaneous_booking_uses_real_independent_transactions(mysql_engine, mode, monkeypatch):
    """Same resource admits one; same request returns one ID; separate sessions both succeed."""
    before = data_fingerprints(mysql_engine)
    data = {
        key: str(uuid4())
        for key in (
            "buyer_a",
            "buyer_b",
            "event",
            "session",
            "other_session",
            "zone",
            "type",
            "other_type",
            "seat",
        )
    }
    data["identity_keys"] = []
    try:
        setup_race(mysql_engine, mode, data)
        successful = run_race(data, mode, monkeypatch)
        expected_calls = 2 if mode in {"same_request", "different_sessions"} else 1
        expected_orders = 2 if mode == "different_sessions" else 1
        assert len(successful) == expected_calls and len(set(successful)) == expected_orders
        with mysql_engine.connect() as connection:
            actual = (
                connection.execute(
                    select(ORDERS.c.id).where(
                        ORDERS.c.session_id.in_([data["session"], data["other_session"]])
                    )
                )
                .scalars()
                .all()
            )
            assert len(actual) == expected_orders
    finally:
        cleanup_race(mysql_engine, data)
    assert data_fingerprints(mysql_engine) == before
