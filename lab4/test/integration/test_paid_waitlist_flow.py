"""Integrate paid booking, refund, promotion, check-in, and reporting on MySQL."""

import csv
from collections import Counter
from datetime import timedelta
from decimal import Decimal
from io import StringIO
from uuid import uuid4

import pytest
from sqlalchemy import select, text

from test_booking_mysql import booking_fixture
from test_workflows_mysql import new_person, token, workflow_fixture
from ticketing.application.booking import BookingItem, BookingRequest
from ticketing.application.payments import PaymentRequest
from ticketing.domain.common import StateConflict
from ticketing.domain.orders import OrderState, PaymentState, TicketState
from ticketing.infrastructure.tables import (
    ACTIVE_CLAIMS,
    AUDIT_LOGS,
    EVENTS,
    NOTIFICATIONS,
    ORDERS,
    PAYMENTS,
    REFUNDS,
    SESSIONS,
    TICKETS,
    TICKET_TYPES,
    USERS,
)
from ticketing.infrastructure.tables.processing import RefundState
from ticketing.infrastructure.tables.workflows import CHECKINS, WAIT_ENTRIES

pytestmark = pytest.mark.mysql


@pytest.fixture(scope="module")
def rollback_check(mysql_engine):
    """Check the fixture's rollback from a separate connection after the case tears down."""
    tracked = {}
    yield tracked
    if tracked:
        with mysql_engine.connect() as connection:
            for column, identifiers in tracked.items():
                leftover = connection.execute(select(column).where(column.in_(identifiers))).first()
                assert leftover is None, f"Rows survived rollback in {column.table.name}"
            version = connection.execute(text("SELECT VERSION()")).scalar_one()
        print(
            f"\nRollback verified on MySQL {version}: zero tracked rows remained in {len(tracked)} tables"
        )


def assert_only_claim(connection, session_id, ticket_id):
    claims = (
        connection.execute(
            select(ACTIVE_CLAIMS.c.ticket_id).where(ACTIVE_CLAIMS.c.session_id == session_id)
        )
        .scalars()
        .all()
    )
    assert claims == [ticket_id]


def test_paid_booking_refund_promotes_and_checks_in_waiter(flow, rollback_check):
    db, seed, clock = flow["db"], flow["seed"], flow["clock"]
    event_id, session_id, type_id = seed["event"], seed["session"], seed["type"]
    start = clock.value + timedelta(days=5)
    db.execute(
        SESSIONS.update()
        .where(SESSIONS.c.id == session_id)
        .values(
            capacity=1,
            starts_at=start,
            ends_at=start + timedelta(hours=2),
        )
    )
    db.execute(TICKET_TYPES.update().where(TICKET_TYPES.c.id == type_id).values(capacity=1))
    organizer = token(flow)
    waiter, waiter_key = new_person(flow)
    rollback_check.update(
        {
            EVENTS.c.id: [event_id],
            SESSIONS.c.event_id: [event_id],
            ORDERS.c.session_id: [session_id],
            TICKETS.c.session_id: [session_id],
            ACTIVE_CLAIMS.c.session_id: [session_id],
            WAIT_ENTRIES.c.session_id: [session_id],
            TICKET_TYPES.c.session_id: [session_id],
            USERS.c.id: [seed["user"], seed["admin"], str(waiter.user.id)],
            NOTIFICATIONS.c.recipient_user_id: [seed["user"], str(waiter.user.id)],
        }
    )
    booking, payments, waitlist = flow["booking"], flow["payments"], flow["waitlist"]
    refunds, checkins, reports = flow["refunds"], flow["checkins"], flow["reports"]
    price = Decimal("10.00")

    booking_request = BookingRequest(
        str(uuid4()), session_id, (BookingItem(flow["keys"][0], type_id, price),)
    )
    first_order = booking.create_order(organizer, booking_request)
    draft = booking.order_detail(organizer, first_order)
    assert draft["state"] == OrderState.PENDING_PAYMENT
    assert draft["total_amount"] == price
    assert draft["pay_deadline"] == clock.value + timedelta(minutes=15)
    payment_id = payments.simulate(
        organizer, PaymentRequest(str(uuid4()), first_order, PaymentState.SUCCEEDED)
    )
    paid = booking.order_detail(organizer, first_order)
    [first_ticket] = paid["tickets"]
    assert paid["state"] == OrderState.CONFIRMED and first_ticket["state"] == TicketState.REGISTERED
    assert first_ticket["credential"]
    assert_only_claim(db, session_id, first_ticket["id"])
    print("Booking/payment: order confirmed, ticket registered, amount 10.00, occupied 1/1")

    sold_out_request = BookingRequest(
        str(uuid4()), session_id, (BookingItem(waiter_key, type_id, price),)
    )
    with pytest.raises(StateConflict, match="名额不足"):
        booking.create_order(waiter.token, sold_out_request)
    assert (
        db.execute(
            select(ORDERS.c.id).where(ORDERS.c.request_id == sold_out_request.request_id)
        ).first()
        is None
    )
    entry_id = waitlist.join(waiter.token, session_id, type_id, waiter_key)
    assert waitlist.join(waiter.token, session_id, type_id, waiter_key) == entry_id
    [entry] = waitlist.list(waiter.token)
    assert entry["state"] == "waiting" and entry["ticket_id"] is None
    assert_only_claim(db, session_id, first_ticket["id"])
    print("Waitlist: sold-out order rejected, repeated join returned the same entry, occupied 1/1")

    [refund_id] = refunds.request(organizer, [first_ticket["id"]], str(uuid4()))
    submitted = booking.order_detail(organizer, first_order)
    assert submitted["tickets"][0]["state"] == TicketState.REFUNDING
    assert submitted["refunds"][0]["amount"] == Decimal("9.00")
    assert waitlist.list(waiter.token)[0]["state"] == "waiting"
    assert_only_claim(db, session_id, first_ticket["id"])
    print("Refund pending: 9.00 quoted on 10.00, first ticket still occupies the place")

    refunds.simulate(organizer, refund_id, success=True)
    refunds.deliver(organizer, refund_id)
    refunded = booking.order_detail(organizer, first_order)
    assert refunded["state"] == OrderState.CLOSED
    assert refunded["tickets"][0]["state"] == TicketState.REFUNDED
    assert refunded["tickets"][0]["credential"] == ""
    [refund] = refunded["refunds"]
    assert (refund["state"], refund["amount"]) == (RefundState.SUCCEEDED, Decimal("9.00"))
    [promotion] = waitlist.list(waiter.token)
    assert (promotion["id"], promotion["state"]) == (entry_id, "promoted")
    second_ticket_id = promotion["ticket_id"]
    second_order = db.execute(
        select(TICKETS.c.order_id).where(TICKETS.c.id == second_ticket_id)
    ).scalar_one()
    promoted = booking.order_detail(waiter.token, second_order)
    assert promoted["state"] == OrderState.PENDING_PAYMENT
    assert promoted["pay_deadline"] == clock.value + timedelta(minutes=15)
    assert promoted["tickets"][0]["state"] == TicketState.PENDING_PAYMENT
    assert_only_claim(db, session_id, second_ticket_id)
    [notice] = [m for m in flow["notices"].messages(waiter.token) if m["subject"] == "候补已递补"]
    assert notice["object_id"] == second_order and "15分钟" in notice["body"]
    print(
        "Promotion: refund succeeded once, first credential revoked, second order pending with 15-minute deadline, one notice"
    )

    clock.value += timedelta(minutes=1)
    second_payment = payments.simulate(
        waiter.token, PaymentRequest(str(uuid4()), second_order, PaymentState.SUCCEEDED)
    )
    [second_ticket] = booking.order_detail(waiter.token, second_order)["tickets"]
    assert second_ticket["state"] == TicketState.REGISTERED and second_ticket["credential"]
    clock.value = start
    with pytest.raises(StateConflict, match="凭证无效或已永久撤销"):
        checkins.scan(organizer, session_id, first_ticket["credential"])
    admitted = checkins.scan(organizer, session_id, second_ticket["credential"])
    duplicate = checkins.scan(organizer, session_id, second_ticket["credential"])
    assert admitted["valid"] and not admitted["duplicate"] and duplicate["duplicate"]
    assert admitted["checkin_id"] == duplicate["checkin_id"]
    facts = (
        db.execute(select(CHECKINS.c.effective).where(CHECKINS.c.ticket_id == second_ticket_id))
        .scalars()
        .all()
    )
    assert facts == [True]
    assert_only_claim(db, session_id, second_ticket_id)
    print(
        "Check-in: refunded credential rejected, promoted credential admitted, duplicate scan reused the single fact"
    )

    stats = next(row for row in reports.statistics(organizer, event_id) if row["id"] == type_id)
    stat_keys = (
        "registered",
        "pending",
        "refunding",
        "occupied",
        "unallocated",
        "waitlist",
        "checked",
        "refunded",
    )
    assert tuple(stats[key] for key in stat_keys) == (1, 0, 0, 1, 0, 0, 1, 1)
    exported = reports.export(
        organizer, {"event_id": event_id, "session_id": session_id, "state": "checked_in"}
    )
    assert exported.startswith(b"\xef\xbb\xbf")
    [row] = list(csv.DictReader(StringIO(exported.decode("utf-8-sig"))))
    assert row["ticket_id"] == second_ticket_id and row["state"] == TicketState.CHECKED_IN
    assert row["checked_at"] and "*" in row["phone"] and "*" in row["document"]
    expected_audit = {
        ("payment.result_applied", payment_id),
        ("payment.result_applied", second_payment),
        ("waitlist.promoted", entry_id),
        ("refund.result_applied", refund_id),
        ("checkin.online", second_ticket_id),
        ("roster.exported", event_id),
    }
    object_ids = {object_id for _, object_id in expected_audit}
    log_counts = Counter(
        db.execute(
            select(AUDIT_LOGS.c.action, AUDIT_LOGS.c.object_id).where(
                AUDIT_LOGS.c.object_id.in_(object_ids)
            )
        ).tuples()
    )
    assert all(log_counts[event] == 1 for event in expected_audit)
    rollback_check.update(
        {
            PAYMENTS.c.id: [payment_id, second_payment],
            REFUNDS.c.id: [refund_id],
            CHECKINS.c.id: [admitted["checkin_id"]],
            AUDIT_LOGS.c.object_id: list(object_ids),
        }
    )
    print(
        "Reporting: checked in 1, refunded 1, occupied 1/1, waiting 0, masked CSV rows 1, matching audit events 6"
    )
