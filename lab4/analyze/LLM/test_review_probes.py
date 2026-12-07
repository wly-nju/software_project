"""Reproduce the five LLM findings without changing the Lab 3 application."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
import runpy
from threading import Event
from uuid import uuid4

import pytest
from sqlalchemy import select

from test_booking_concurrency import cleanup_race, setup_race
from test_booking_mysql import booking_fixture, create, request_for
from test_workflows_mysql import cancel_session, make_ticket, session, token, workflow_fixture
from ticketing.application.booking import BookingItem, BookingRequest
from ticketing.application.cancellations import CancellationService
from ticketing.application.payments import PaymentRequest, PaymentService
from ticketing.application.refunds import RefundService
from ticketing.application.ticket_store import TicketStore
from ticketing.domain.access import AccountKind
from ticketing.domain.common import DomainError
from ticketing.domain.orders import PaymentState
from ticketing.infrastructure.tables import ACTIVE_CLAIMS, EVENTS, ORDERS, REFUNDS, TICKETS, TICKET_TYPES, USERS
from ticketing.infrastructure.tables.workflows import (
    CANCELLED_TICKETS, CANCELLATION_REQUESTS, REFUND_BATCHES, REFUND_CASES, REFUND_RESULTS,
)


@pytest.mark.mysql
def test_order_total_guard_rejects_before_persistence(booking_env):
    env = booking_env
    price = Decimal("600000000000.00")
    env["db"].execute(
        TICKET_TYPES.update().where(TICKET_TYPES.c.id == env["seed"]["type"]).values(price=price)
    )
    request = request_for(env, (0, 1), price=price)

    with pytest.raises(DomainError, match="金额超出当前存储格式") as error:
        create(env, request)

    order = env["db"].execute(select(ORDERS.c.id).where(ORDERS.c.request_id == request.request_id))
    claims = env["db"].execute(
        select(ACTIVE_CLAIMS.c.ticket_id).where(ACTIVE_CLAIMS.c.session_id == request.session_id)
    )
    assert order.first() is None and claims.first() is None
    print(f"LLM-01: {price} x 2 => {error.value}; no order or claims")


@pytest.mark.mysql
@pytest.mark.parametrize("known_before_batch", [True, False], ids=["receipt-first", "batch-first"])
def test_cancellation_batch_handles_pending_ordinary_refund(flow, known_before_batch):
    ticket = make_ticket(flow)
    flow["clock"].value = session(flow).starts_at - timedelta(days=5)
    service = flow["refunds"]
    [ordinary] = service.request(token(flow), [ticket["id"]], str(uuid4()))
    if known_before_batch:
        service.simulate(token(flow), ordinary, success=True, defer_result=True)

    batch = cancel_session(flow)
    [cancellation] = flow["cancel"].start_batch(flow["admin"], batch)
    if not known_before_batch:
        service.simulate(token(flow), ordinary, success=True, defer_result=True)

    db = flow["db"]
    case = db.execute(select(REFUND_CASES).where(REFUND_CASES.c.refund_id == ordinary)).one()
    receipt = db.execute(select(REFUND_RESULTS).where(REFUND_RESULTS.c.refund_id == ordinary)).first()
    amount = db.execute(select(REFUNDS.c.amount).where(REFUNDS.c.id == cancellation)).scalar_one()

    if known_before_batch:
        assert not case.superseded and receipt.delivered_at is not None
        assert amount == Decimal("1.00")
        print("LLM-02 receipt-first: ordinary receipt delivered; batch refund 1.00")
    else:
        assert case.superseded and receipt is None
        assert amount == Decimal("10.00")
        print("LLM-02 batch-first: ordinary case superseded; late simulation wrote no receipt")


def cleanup_refund_race(engine, data):
    """Remove only the extra children of the existing synthetic race fixture."""
    order_ids = select(ORDERS.c.id).where(ORDERS.c.session_id == data["session"])
    ticket_ids = select(TICKETS.c.id).where(TICKETS.c.order_id.in_(order_ids))
    refund_ids = select(REFUNDS.c.id).where(REFUNDS.c.ticket_id.in_(ticket_ids))
    with engine.begin() as db:
        for table in (REFUND_RESULTS, REFUND_CASES):
            db.execute(table.delete().where(table.c.refund_id.in_(refund_ids)))
        db.execute(CANCELLED_TICKETS.delete().where(CANCELLED_TICKETS.c.ticket_id.in_(ticket_ids)))
        db.execute(REFUND_BATCHES.delete().where(REFUND_BATCHES.c.session_id == data["session"]))
        db.execute(CANCELLATION_REQUESTS.delete().where(CANCELLATION_REQUESTS.c.event_id == data["event"]))
    cleanup_race(engine, data)
    with engine.connect() as db:
        assert db.execute(select(EVENTS.c.id).where(EVENTS.c.id == data["event"])).first() is None
        assert db.execute(select(USERS.c.id).where(USERS.c.id.in_([data["buyer_a"], data["buyer_b"]]))).first() is None


@pytest.mark.mysql
@pytest.mark.mysql_race
def test_refund_receipt_arrives_after_batch_snapshot(mysql_engine, monkeypatch):
    """Observe the result of a real two-transaction interleaving under MySQL RR."""
    data = {key: str(uuid4()) for key in (
        "buyer_a", "buyer_b", "event", "session", "other_session",
        "zone", "type", "other_type", "seat",
    )}
    data["identity_keys"] = []
    try:
        setup_race(mysql_engine, "same_identity", data)
        with mysql_engine.begin() as db:
            db.execute(USERS.update().where(USERS.c.id == data["buyer_b"]).values(
                account_kind=AccountKind.ADMINISTRATOR,
            ))
        buyer, admin = (login.token for login in data["logins"])
        booking = data["booking"]
        store = booking.store
        refund = RefundService(store)
        admin_store = TicketStore(data["auth"], store.privacy)
        cancel = CancellationService(admin_store)
        request = BookingRequest(str(uuid4()), data["session"], (
            BookingItem(data["identity_keys"][0], data["type"], Decimal("10.00")),
        ))
        order_id = booking.create_order(buyer, request)
        PaymentService(store).simulate(buyer, PaymentRequest(str(uuid4()), order_id, PaymentState.SUCCEEDED))
        [ticket] = booking.order_detail(buyer, order_id)["tickets"]
        [ordinary] = refund.request(buyer, [ticket["id"]], str(uuid4()))
        [batch] = cancel.direct(admin, data["event"], data["session"], "合成退款并发验证")

        snapshot_ready = Event()
        receipt_committed = Event()
        lock_session = admin_store.lock_session

        def pause_before_lock(connection, session_id):
            assert connection.get_isolation_level() == "REPEATABLE READ"
            snapshot_ready.set()
            assert receipt_committed.wait(8), "ordinary simulation did not finish in time"
            return lock_session(connection, session_id)

        monkeypatch.setattr(admin_store, "lock_session", pause_before_lock)
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(cancel.start_batch, admin, batch)
            try:
                assert snapshot_ready.wait(8), "batch did not reach the session lock"
                refund.simulate(buyer, ordinary, success=True, defer_result=True)
            finally:
                receipt_committed.set()
            [cancellation] = future.result(timeout=8)

        with mysql_engine.connect() as db:
            case = db.execute(select(REFUND_CASES).where(REFUND_CASES.c.refund_id == ordinary)).one()
            receipt = db.execute(select(REFUND_RESULTS).where(REFUND_RESULTS.c.refund_id == ordinary)).one()
            amount = db.execute(select(REFUNDS.c.amount).where(REFUNDS.c.id == cancellation)).scalar_one()
        assert case.superseded and receipt.delivered_at is None
        assert amount == Decimal("10.00")
        print("LLM-02 concurrent: REPEATABLE READ; superseded=true; delivered_at=NULL; batch refund 10.00")
    finally:
        cleanup_refund_race(mysql_engine, data)
    print("LLM-02 concurrent: synthetic event and users removed")


@pytest.fixture(scope="module")
def injection_results(tmp_path_factory):
    fixture = runpy.run_path(str(Path(__file__).resolve().parents[1] / "Pylint" / "run_injections.py"))
    root = tmp_path_factory.mktemp("llm-injections")
    fixture["unpack_baseline"](root)
    source = root / fixture["REL"]
    baseline = fixture["probe"](source)
    changed = source.read_text(encoding="utf-8")
    for _, _, snippet, replacement, _ in fixture["MUTATIONS"]:
        assert changed.count(snippet) == 1
        changed = changed.replace(snippet, replacement, 1)
    source.write_text(changed, encoding="utf-8", newline="\n")
    return baseline, fixture["probe"](source)


@pytest.mark.parametrize(
    ("finding", "function", "expected", "observed"),
    [
        ("LLM-03", "require_aware", "accepted", "NameError"),
        ("LLM-04", "require_capacity", "DomainError", "accepted"),
        ("LLM-05", "require_amount", "accepted", "DomainError"),
    ],
    ids=["aware-date", "negative-capacity", "zero-amount"],
)
def test_injected_behavior(injection_results, finding, function, expected, observed):
    baseline, injected = injection_results
    assert baseline[function] == expected and injected[function] == observed
    print(f"{finding} {function}: baseline={expected}; injected={observed}")
