"""Verify current refund reads and public availability against an actual MySQL database."""

from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Event
from uuid import uuid4

import pytest
from sqlalchemy import select

from test_booking_concurrency import setup_race
from test_booking_mysql import booking_fixture
from test_review_probes import cleanup_refund_race
from test_workflows_mysql import workflow_fixture
from ticketing.application.booking import BookingItem, BookingRequest
from ticketing.application.cancellations import CancellationService
from ticketing.application.payments import PaymentRequest, PaymentService
from ticketing.application.refunds import RefundService
from ticketing.application.ticket_store import TicketStore
from ticketing.domain.access import AccountKind
from ticketing.domain.catalog import SalesStatus
from ticketing.domain.orders import PaymentState, TicketState
from ticketing.infrastructure.tables import EVENTS, REFUNDS, SESSIONS, TICKETS, USERS
from ticketing.infrastructure.tables.processing import RefundState
from ticketing.infrastructure.tables.workflows import REFUND_CASES, REFUND_RESULTS


pytestmark = pytest.mark.mysql


@pytest.mark.mysql_race
@pytest.mark.parametrize("defer_result", [True, False], ids=["receipt-pending", "receipt-applied"])
def test_refund_batch_counts_success_recorded_after_snapshot(mysql_engine, monkeypatch, defer_result):
    data = {
        key: str(uuid4())
        for key in (
            "buyer_a", "buyer_b", "event", "session", "other_session",
            "zone", "type", "other_type", "seat",
        )
    }
    data["identity_keys"] = []
    try:
        setup_race(mysql_engine, "same_identity", data)
        with mysql_engine.begin() as db:
            db.execute(USERS.update().where(USERS.c.id == data["buyer_b"]).values(
                account_kind=AccountKind.ADMINISTRATOR,
            ))
        buyer, admin = (login.token for login in data["logins"])
        booking = data["booking"]
        refund = RefundService(booking.store)
        admin_store = TicketStore(data["auth"], booking.store.privacy)
        cancel = CancellationService(admin_store)
        request = BookingRequest(str(uuid4()), data["session"], (
            BookingItem(data["identity_keys"][0], data["type"], Decimal("10.00")),
        ))
        order = booking.create_order(buyer, request)
        PaymentService(booking.store).simulate(
            buyer, PaymentRequest(str(uuid4()), order, PaymentState.SUCCEEDED)
        )
        [ticket] = booking.order_detail(buyer, order)["tickets"]
        [ordinary] = refund.request(buyer, [ticket["id"]], str(uuid4()))
        [batch] = cancel.direct(admin, data["event"], data["session"], "退款并发回归")

        snapshot_read, receipt_committed = Event(), Event()
        lock_session = admin_store.lock_session

        def wait_after_snapshot(connection, session_id):
            assert connection.get_isolation_level() == "REPEATABLE READ"
            snapshot_read.set()
            assert receipt_committed.wait(8), "receipt transaction did not finish"
            return lock_session(connection, session_id)

        with monkeypatch.context() as patch:
            patch.setattr(admin_store, "lock_session", wait_after_snapshot)
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(cancel.start_batch, admin, batch)
                try:
                    assert snapshot_read.wait(8), "batch did not read its snapshot"
                    refund.simulate(buyer, ordinary, success=True, defer_result=defer_result)
                finally:
                    receipt_committed.set()
                [remainder] = future.result(timeout=8)

        with mysql_engine.connect() as db:
            amount = db.execute(select(REFUNDS.c.amount).where(REFUNDS.c.id == remainder)).scalar_one()
            assert amount == Decimal("3.00"), f"expected 3.00 after partial refund, got {amount}"
            prior = db.execute(select(REFUNDS).where(REFUNDS.c.id == ordinary)).one()
            case = db.execute(select(REFUND_CASES).where(REFUND_CASES.c.refund_id == ordinary)).one()
            receipt = db.execute(select(REFUND_RESULTS).where(REFUND_RESULTS.c.refund_id == ordinary)).one()
            assert prior.amount == Decimal("7.00") and prior.state == RefundState.SUCCEEDED
            assert not case.superseded and receipt.delivered_at is not None

        assert cancel.start_batch(admin, batch) == [remainder]
        refund.simulate(admin, remainder, success=True)
        refund.deliver(admin, remainder)
        with mysql_engine.connect() as db:
            amounts = db.execute(select(REFUNDS.c.amount).where(
                REFUNDS.c.ticket_id == ticket["id"], REFUNDS.c.state == RefundState.SUCCEEDED,
            )).scalars().all()
            assert sorted(amounts) == [Decimal("3.00"), Decimal("7.00")]
            assert db.execute(select(TICKETS.c.state).where(TICKETS.c.id == ticket["id"])).scalar_one() == TicketState.INVALIDATED
        print("Refund race: prior 7.00 + batch 3.00, receipt delivered, ticket invalidated, repeated delivery unchanged")
    finally:
        cleanup_refund_race(mysql_engine, data)
        print("Refund race: synthetic event and users removed")


@pytest.mark.parametrize(
    ("status", "capacity", "expected_available", "label"),
    [
        (SalesStatus.CANCELLED, 3, False, "已取消"),
        (SalesStatus.PAUSED, 3, False, "暂停"),
        (SalesStatus.OPEN, 0, False, "售票中"),
        (SalesStatus.OPEN, 3, True, "售票中"),
    ],
    ids=["cancelled", "paused", "sold-out", "available"],
)
def test_public_availability_filter_uses_sellable_quantity(flow, status, capacity, expected_available, label):
    event_id = flow["seed"]["event"]
    name = "集成余量" + uuid4().hex
    db = flow["db"]
    db.execute(EVENTS.update().where(EVENTS.c.id == event_id).values(name=name))
    db.execute(SESSIONS.update().where(SESSIONS.c.event_id == event_id).values(
        capacity=capacity, sales_status=status,
    ))
    search = flow["search"]
    [visible] = search.query({"keyword": name})
    assert visible["display_status"] == label
    assert (visible["available"] > 0) == expected_available
    assert bool(search.query({"keyword": name, "status": "有余量"})) == expected_available
    assert search.query({"keyword": name, "status": "满额"}) == ([visible] if capacity == 0 else [])
