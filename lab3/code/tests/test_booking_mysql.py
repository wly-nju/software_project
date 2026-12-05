"""Atomic booking, actual stored payment times, retries and mixed free/paid expiry."""

from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from ticketing.application import booking as booking_module
from ticketing.application import payments as payments_module
from ticketing.application.auth import AuthService
from ticketing.application.booking import BookingItem, BookingRequest, BookingService
from ticketing.application.context import AccessDenied, ApplicationError, Database
from ticketing.application.identities import IdentityService, SpectatorInput
from ticketing.application.payments import PaymentRequest, PaymentService
from ticketing.application.ticket_store import TicketStore
from ticketing.domain.catalog import EventStatus, SalesStatus
from ticketing.domain.common import StateConflict, utc_now
from ticketing.domain.orders import OrderState, PaymentState, TicketState
from ticketing.infrastructure.passwords import hash_password
from ticketing.infrastructure.privacy import Privacy, load_keys
from ticketing.infrastructure.tables import (
    ACTIVE_CLAIMS,
    CREDENTIALS,
    EVENTS,
    IDENTITIES,
    NOTIFICATIONS,
    ORDERS,
    PAYMENT_RESULTS,
    PAYMENTS,
    REFUNDS,
    SESSION_SEATS,
    SESSIONS,
    TICKETS,
    TICKET_TYPES,
)
from ticketing.infrastructure.tables.processing import RefundState

pytestmark = pytest.mark.mysql
PASSWORD = "synthetic-booking-password"


@dataclass
class Clock:
    """Only tests inject time; no desktop input can choose the server clock."""

    value: object

    def __call__(self):
        return self.value


@pytest.fixture(name="booking_env")
def booking_fixture(mysql_db, mysql_seed):
    """Use the existing authenticated synthetic users and transaction rollback boundary."""
    from ticketing.infrastructure.tables import USERS  # pylint: disable=import-outside-toplevel

    password_hash = hash_password(PASSWORD)
    for key in ("user", "admin"):
        mysql_db.execute(
            USERS.update().where(USERS.c.id == mysql_seed[key]).values(password_hash=password_hash)
        )
    auth = AuthService(Database(mysql_db))
    login = auth.login("fixture_" + mysql_seed["user"], PASSWORD)
    clock = Clock(utc_now())
    privacy = Privacy(load_keys(Path(__file__).resolve().parents[1] / "security.local.toml"))
    identities = IdentityService(auth, privacy)
    specs = [
        SpectatorInput("测试观演人" + str(index), "DEMO-" + uuid4().hex, "13800000000")
        for index in range(4)
    ]
    keys = [identities.add(login.token, spec) for spec in specs]
    store = TicketStore(auth, privacy, clock)
    mysql_db.execute(
        EVENTS.update()
        .where(EVENTS.c.id == mysql_seed["event"])
        .values(status=EventStatus.PUBLISHED)
    )
    mysql_db.execute(
        SESSIONS.update()
        .where(SESSIONS.c.event_id == mysql_seed["event"])
        .values(
            sales_opens_at=clock.value - timedelta(hours=1),
            sales_closes_at=clock.value + timedelta(hours=1),
            sales_status=SalesStatus.OPEN,
        )
    )
    return {
        "auth": auth,
        "login": login,
        "clock": clock,
        "identities": identities,
        "keys": keys,
        "specs": specs,
        "store": store,
        "booking": BookingService(store),
        "payments": PaymentService(store),
        "db": mysql_db,
        "seed": mysql_seed,
    }


def request_for(env, indices=(0,), *, price=Decimal("10"), seat=None) -> BookingRequest:
    """A normal new request uses distinct linked spectators."""
    return BookingRequest(
        str(uuid4()),
        env["seed"]["session"],
        tuple(
            BookingItem(env["keys"][index], env["seed"]["type"], price, seat) for index in indices
        ),
    )


def create(env, request=None) -> str:
    """Use the same service entry point as the desktop."""
    return env["booking"].create_order(env["login"].token, request or request_for(env))


def detail(env, order_id: str) -> dict:
    """Read credentials/status through owner authorization, not raw table access."""
    return env["booking"].order_detail(env["login"].token, order_id)


def count(env, table) -> int:
    """Count only the synthetic buyer's records, even if the user has existing real data."""
    orders = select(ORDERS.c.id).where(ORDERS.c.buyer_user_id == env["seed"]["user"])
    tickets = select(TICKETS.c.id).where(TICKETS.c.order_id.in_(orders))
    payments = select(PAYMENTS.c.id).where(PAYMENTS.c.order_id.in_(orders))
    filters = {
        ORDERS: ORDERS.c.id.in_(orders),
        ACTIVE_CLAIMS: ACTIVE_CLAIMS.c.ticket_id.in_(tickets),
        CREDENTIALS: CREDENTIALS.c.ticket_id.in_(tickets),
        PAYMENTS: PAYMENTS.c.id.in_(payments),
        PAYMENT_RESULTS: PAYMENT_RESULTS.c.payment_id.in_(payments),
        REFUNDS: REFUNDS.c.payment_id.in_(payments),
        NOTIFICATIONS: NOTIFICATIONS.c.recipient_user_id == env["seed"]["user"],
    }
    statement = select(func.count()).select_from(table).where(filters[table])
    return env["db"].execute(statement).scalar_one()


def free_type(env) -> str:
    """Keep capacities consistent with a valid paid-plus-free configuration."""
    env["db"].execute(
        SESSIONS.update().where(SESSIONS.c.id == env["seed"]["session"]).values(capacity=4)
    )
    type_id = str(uuid4())
    env["db"].execute(
        TICKET_TYPES.insert().values(
            id=type_id,
            session_id=env["seed"]["session"],
            name="免费类别",
            capacity=1,
            price=Decimal("0"),
            rules={"description": "测试免费规则"},
        )
    )
    return type_id


def test_mixed_order_payment_preserves_free_credential(booking_env) -> None:
    """Payment confirms only pending paid children; free tickets are already valid."""
    env = booking_env
    free_id = free_type(env)
    request = request_for(env)
    request = BookingRequest(
        request.request_id,
        request.session_id,
        request.items + (BookingItem(env["keys"][1], free_id, Decimal("0")),),
    )
    order_id = create(env, request)
    assert count(env, ACTIVE_CLAIMS) == 2 and count(env, CREDENTIALS) == 1
    payment = PaymentRequest(str(uuid4()), order_id, PaymentState.SUCCEEDED)
    payment_id = env["payments"].simulate(env["login"].token, payment)
    assert env["payments"].simulate(env["login"].token, payment) == payment_id
    env["payments"].deliver(env["login"].token, payment_id)
    assert count(env, ACTIVE_CLAIMS) == 2 and count(env, CREDENTIALS) == 2
    assert count(env, PAYMENTS) == 1
    assert all(item["credential"] for item in detail(env, order_id)["tickets"])


def test_order_request_retries_and_payload_conflict(booking_env) -> None:
    """Same request recovers an old order even after sales close; changed payload is refused."""
    env, request = booking_env, request_for(booking_env)
    order_id = create(env, request)
    env["clock"].value += timedelta(hours=2)
    assert create(env, request) == order_id and count(env, ORDERS) == 3
    altered = BookingRequest(
        request.request_id,
        request.session_id,
        (BookingItem(env["keys"][1], env["seed"]["type"], Decimal("10")),),
    )
    with pytest.raises(AccessDenied):
        create(env, altered)
    assert count(env, ACTIVE_CLAIMS) == 1


def test_fourth_item_conflict_rolls_back_entire_submission(booking_env) -> None:
    """Three valid items do not leave partial orders when the fourth exhausts capacity."""
    env = booking_env
    before = count(env, ORDERS)
    with pytest.raises(StateConflict):
        create(env, request_for(env, (0, 1, 2, 3)))
    assert count(env, ORDERS) == before
    assert count(env, ACTIVE_CLAIMS) == count(env, CREDENTIALS) == 0


def test_failed_and_cancelled_payment_keep_original_deadline(booking_env) -> None:
    """New attempts do not silently restart the fifteen-minute clock or release seats."""
    env = booking_env
    order_id = create(env)
    deadline = detail(env, order_id)["pay_deadline"]
    for choice in (PaymentState.FAILED, PaymentState.CANCELLED):
        env["clock"].value += timedelta(minutes=3)
        env["payments"].simulate(env["login"].token, PaymentRequest(str(uuid4()), order_id, choice))
        assert detail(env, order_id)["pay_deadline"] == deadline
        assert detail(env, order_id)["state"] == OrderState.PENDING_PAYMENT
    assert count(env, ACTIVE_CLAIMS) == 1 and count(env, CREDENTIALS) == 0


def test_payment_at_deadline_is_expired_and_free_ticket_survives(booking_env) -> None:
    """User-confirmed exact boundary closes paid children but preserves free participation."""
    env = booking_env
    free_id = free_type(env)
    request = request_for(env)
    request = BookingRequest(
        request.request_id,
        request.session_id,
        request.items + (BookingItem(env["keys"][1], free_id, Decimal("0")),),
    )
    order_id = create(env, request)
    env["clock"].value = detail(env, order_id)["pay_deadline"]
    with pytest.raises(StateConflict):
        env["payments"].simulate(
            env["login"].token, PaymentRequest(str(uuid4()), order_id, PaymentState.SUCCEEDED)
        )
    states = [item["state"] for item in detail(env, order_id)["tickets"]]
    assert sorted(states) == sorted([TicketState.CANCELLED, TicketState.REGISTERED])
    assert detail(env, order_id)["state"] == OrderState.CONFIRMED
    assert count(env, ACTIVE_CLAIMS) == count(env, CREDENTIALS) == 1
    assert not env["payments"].check_expiry(env["login"].token, order_id)


def test_late_notification_is_not_automatically_late_payment(booking_env) -> None:
    """A timely actual payment may confirm a still-pending order after its deadline."""
    env = booking_env
    order_id = create(env)
    deadline = detail(env, order_id)["pay_deadline"]
    env["clock"].value = deadline - timedelta(microseconds=1)
    payment_id = env["payments"].simulate(
        env["login"].token, PaymentRequest(str(uuid4()), order_id, PaymentState.SUCCEEDED, True)
    )
    env["clock"].value = deadline + timedelta(seconds=10)
    env["payments"].deliver(env["login"].token, payment_id)
    assert detail(env, order_id)["tickets"][0]["state"] == TicketState.REGISTERED
    assert count(env, REFUNDS) == 0 and count(env, CREDENTIALS) == 1


@pytest.mark.parametrize("refund_success", [True, False])
def test_released_order_and_once_only_anomaly_refund(booking_env, refund_success) -> None:
    """Resold capacity stays with the new order; failed refunds retry the same original key."""
    env = booking_env
    order_id = create(env)
    payment_id = env["payments"].simulate(
        env["login"].token, PaymentRequest(str(uuid4()), order_id, PaymentState.SUCCEEDED, True)
    )
    env["clock"].value = detail(env, order_id)["pay_deadline"] + timedelta(seconds=1)
    assert env["payments"].check_expiry(env["login"].token, order_id)
    assert not env["payments"].check_expiry(env["login"].token, order_id)
    new_id = create(env, request_for(env, (1,)))
    env["payments"].deliver(env["login"].token, payment_id, refund_success=refund_success)
    assert detail(env, order_id)["tickets"][0]["state"] == TicketState.CANCELLED
    assert detail(env, new_id)["tickets"][0]["state"] == TicketState.PENDING_PAYMENT
    assert count(env, ACTIVE_CLAIMS) == 1 and count(env, CREDENTIALS) == 0
    assert count(env, REFUNDS) == 1
    env["payments"].simulate_refund(env["login"].token, payment_id, success=True)
    env["payments"].simulate_refund(env["login"].token, payment_id, success=False)
    env["payments"].deliver(env["login"].token, payment_id)
    assert count(env, REFUNDS) == 1
    assert detail(env, order_id)["refunds"][0]["state"] == RefundState.SUCCEEDED


def test_two_successful_provider_attempts_do_not_double_issue(booking_env) -> None:
    """The second actual charge becomes an anomaly refund, not another credential."""
    env = booking_env
    order_id = create(env)
    payments = [
        env["payments"].simulate(
            env["login"].token, PaymentRequest(str(uuid4()), order_id, PaymentState.SUCCEEDED, True)
        )
        for _ in range(2)
    ]
    for payment_id in payments:
        env["payments"].deliver(env["login"].token, payment_id)
    assert count(env, CREDENTIALS) == count(env, ACTIVE_CLAIMS) == count(env, REFUNDS) == 1
    assert {row["state"] for row in detail(env, order_id)["payments"]} == {
        PaymentState.SUCCEEDED,
        PaymentState.LATE_SUCCESS,
    }


def test_price_snapshot_and_seat_conflict(booking_env) -> None:
    """Seat conflict is atomic, and a later type price cannot rewrite a paid snapshot."""
    env = booking_env
    env["db"].execute(
        TICKET_TYPES.update()
        .where(TICKET_TYPES.c.id == env["seed"]["type"])
        .values(rules={"seat_required": True})
    )
    request = request_for(env, seat=env["seed"]["seat"])
    order_id = create(env, request)
    with pytest.raises(StateConflict):
        create(env, request_for(env, (1,), seat=env["seed"]["seat"]))
    env["db"].execute(
        TICKET_TYPES.update()
        .where(TICKET_TYPES.c.id == env["seed"]["type"])
        .values(price=Decimal("20"))
    )
    other_seat = str(uuid4())
    env["db"].execute(
        SESSION_SEATS.insert().values(
            id=other_seat,
            session_id=env["seed"]["session"],
            zone_id=env["seed"]["zone"],
            label="A02",
        )
    )
    with pytest.raises(StateConflict, match="票价"):
        create(env, request_for(env, (1,), seat=other_seat))
    env["payments"].simulate(
        env["login"].token, PaymentRequest(str(uuid4()), order_id, PaymentState.SUCCEEDED)
    )
    assert detail(env, order_id)["payments"][0]["amount"] == Decimal("10")
    assert detail(env, order_id)["tickets"][0]["price"] == Decimal("10")


def test_same_identity_across_accounts_cannot_hold_twice(booking_env) -> None:
    """An identity key is global, not scoped to the purchasing account."""
    env = booking_env
    create(env)
    username = "proxy_buyer_" + uuid4().hex
    env["auth"].register(username, PASSWORD)
    proxy = env["auth"].login(username, PASSWORD)
    same_key = env["identities"].add(proxy.token, env["specs"][0])
    assert same_key == env["keys"][0]
    with pytest.raises(StateConflict):
        env["booking"].create_order(proxy.token, request_for(env))


def test_business_audit_failure_rolls_back_allocation(booking_env, monkeypatch) -> None:
    """Controlled audit failure happens after writes and must roll back every business row."""
    env = booking_env

    def fail(*_args, **_kwargs):
        raise ApplicationError("合成审计故障")

    before = count(env, ORDERS)
    monkeypatch.setattr(booking_module, "write_audit", fail)
    with pytest.raises(ApplicationError):
        create(env)
    assert count(env, ORDERS) == before and count(env, ACTIVE_CLAIMS) == 0


def test_payment_audit_failure_keeps_callback_retryable(booking_env, monkeypatch) -> None:
    """A callback transaction failure cannot leave confirmed tickets without its payment."""
    env = booking_env
    order_id = create(env)
    payment_id = env["payments"].simulate(
        env["login"].token, PaymentRequest(str(uuid4()), order_id, PaymentState.SUCCEEDED, True)
    )

    def fail(*_args, **_kwargs):
        raise ApplicationError("合成回调审计故障")

    with monkeypatch.context() as patch:
        patch.setattr(payments_module, "write_audit", fail)
        with pytest.raises(ApplicationError):
            env["payments"].deliver(env["login"].token, payment_id)
    assert detail(env, order_id)["state"] == OrderState.PENDING_PAYMENT
    assert count(env, CREDENTIALS) == 0 and count(env, PAYMENT_RESULTS) == 1
    env["payments"].deliver(env["login"].token, payment_id)
    assert count(env, CREDENTIALS) == 1


def test_foreign_order_and_spectator_data_are_not_disclosed(booking_env) -> None:
    """An authenticated outsider still cannot see tickets, credentials or another inbox."""
    env = booking_env
    order_id = create(env)
    payment_id = env["payments"].simulate(
        env["login"].token, PaymentRequest(str(uuid4()), order_id, PaymentState.SUCCEEDED, True)
    )
    username = "other_buyer_" + uuid4().hex
    env["auth"].register(username, PASSWORD)
    outsider = env["auth"].login(username, PASSWORD)
    with pytest.raises(AccessDenied):
        env["booking"].order_detail(outsider.token, order_id)
    with pytest.raises(AccessDenied):
        env["payments"].simulate(
            outsider.token, PaymentRequest(str(uuid4()), order_id, PaymentState.SUCCEEDED)
        )
    with pytest.raises(AccessDenied):
        env["payments"].deliver(outsider.token, payment_id)
    assert not env["identities"].list(outsider.token)
    assert not env["booking"].messages(outsider.token)
    assert env["booking"].messages(env["login"].token)
    plaintext = (
        env["db"]
        .execute(
            select(IDENTITIES.c.encrypted_id).where(IDENTITIES.c.identity_key == env["keys"][0])
        )
        .scalar_one()
    )
    assert b"DEMO-" not in plaintext and count(env, NOTIFICATIONS) == 1


def test_overdue_orders_recover_with_fresh_service_instance(booking_env) -> None:
    """Expiry scans durable rows, without relying on the old login registry or a UI timer."""
    env = booking_env
    order_id = create(env)
    env["clock"].value = detail(env, order_id)["pay_deadline"] + timedelta(seconds=1)
    auth = AuthService(Database(env["db"]))
    restarted = PaymentService(TicketStore(auth, env["store"].privacy, env["clock"]))
    assert restarted.expire_due(env["seed"]["session"]) == 1
    assert restarted.expire_due(env["seed"]["session"]) == 0
    assert detail(env, order_id)["state"] == OrderState.CLOSED
    assert count(env, ACTIVE_CLAIMS) == 0
