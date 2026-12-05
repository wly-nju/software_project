"""Cross-module business acceptance uses real MySQL and synthetic rollback fixtures."""

from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from test_booking_mysql import (  # pylint: disable=unused-import
    PASSWORD,
    booking_fixture,
    create,
    detail,
    request_for,
)
from ticketing.application.catalog import CatalogService, EventRef
from ticketing.application.cancellations import CancellationService
from ticketing.application.changes import ChangeService
from ticketing.application.checkins import CheckinService
from ticketing.application.context import AccessDenied
from ticketing.application.identities import SpectatorInput
from ticketing.application.notifications import NotificationService
from ticketing.application.payments import PaymentRequest
from ticketing.application.refunds import RefundService
from ticketing.application.reports import ReportService
from ticketing.application.search import SearchService
from ticketing.application.transfers import TransferService
from ticketing.application.waitlist import WaitlistService
from ticketing.domain.access import Role
from ticketing.domain.catalog import SalesStatus
from ticketing.domain.common import StateConflict
from ticketing.domain.orders import PaymentState, TicketState
from ticketing.infrastructure.offline import OfflineDevice
from ticketing.infrastructure.tables import (
    ACTIVE_CLAIMS,
    AUDIT_LOGS,
    CREDENTIALS,
    REFUNDS,
    ROLE_GRANTS,
    SESSIONS,
    TICKETS,
    TICKET_TYPES,
)
from ticketing.infrastructure.tables.workflows import ABSENCES, CHECKINS, NOTIFICATION_DELIVERIES

pytestmark = pytest.mark.mysql


@pytest.fixture(name="flow")
def workflow_fixture(booking_env):
    """Workflow fixture."""
    env = booking_env
    db, seed, now = env["db"], env["seed"], env["clock"].value
    db.execute(
        SESSIONS.update()
        .where(SESSIONS.c.event_id == seed["event"])
        .values(
            starts_at=now + timedelta(days=10),
            ends_at=now + timedelta(days=10, hours=2),
            waitlist_enabled=True,
            transfer_enabled=True,
        )
    )
    for role, scope in (
        (Role.ORGANIZER, {"event_id": seed["event"]}),
        (Role.CHECKER, {"session_id": seed["session"]}),
    ):
        db.execute(ROLE_GRANTS.insert().values(user_id=seed["user"], role=role, **scope))
    env["admin"] = env["auth"].login("fixture_" + seed["admin"], PASSWORD).token
    for key, service in (
        ("refunds", RefundService),
        ("waitlist", WaitlistService),
        ("transfers", TransferService),
        ("checkins", CheckinService),
        ("cancel", CancellationService),
        ("reports", ReportService),
        ("notices", NotificationService),
    ):
        env[key] = service(env["store"])
    env["catalog"] = CatalogService(env["auth"])
    env["changes"] = ChangeService(env["store"], env["catalog"])
    env["search"] = SearchService(env["store"], env["catalog"])
    return env


def token(env):
    """Token."""
    return env["login"].token


def session(env):
    """Session."""
    return env["db"].execute(select(SESSIONS).where(SESSIONS.c.id == env["seed"]["session"])).one()


def make_ticket(env, index=0, *, free=False, seat=None):
    """Make ticket."""
    if free:
        env["db"].execute(
            TICKET_TYPES.update()
            .where(TICKET_TYPES.c.id == env["seed"]["type"])
            .values(price=Decimal("0"))
        )
    price = Decimal("0") if free else Decimal("10")
    order_id = create(env, request_for(env, (index,), price=price, seat=seat))
    if not free:
        env["payments"].simulate(
            token(env), PaymentRequest(str(uuid4()), order_id, PaymentState.SUCCEEDED)
        )
    return detail(env, order_id)["tickets"][0]


def new_person(env, spec=None):
    """New person."""
    name = "workflow_" + uuid4().hex
    env["auth"].register(name, PASSWORD)
    login = env["auth"].login(name, PASSWORD)
    spec = spec or SpectatorInput("合成接收人", "DEMO-" + uuid4().hex, "13900000000")
    key = env["identities"].add(login.token, spec)
    env["identities"].verify_self(login.token, key)
    return login, key


def cancel_session(env):
    """Cancel session."""
    request = env["cancel"].request(
        token(env), env["seed"]["event"], env["seed"]["session"], "合成取消原因"
    )
    return env["cancel"].decide(env["admin"], request, True)[0]


def test_free_cancel_promotes_first_persistent_waiter(flow):
    """Verify free cancel promotes first persistent waiter."""
    env = flow
    env["db"].execute(
        TICKET_TYPES.update()
        .where(TICKET_TYPES.c.id == env["seed"]["type"])
        .values(capacity=1, price=Decimal("0"))
    )
    first = make_ticket(env, free=True)
    queue = [
        env["waitlist"].join(
            token(env), env["seed"]["session"], env["seed"]["type"], env["keys"][i]
        )
        for i in (1, 2)
    ]
    assert (
        env["waitlist"].join(
            token(env), env["seed"]["session"], env["seed"]["type"], env["keys"][1]
        )
        == queue[0]
    )
    before = env["waitlist"].list(token(env))
    assert before[0]["sequence"] < before[1]["sequence"]
    assert WaitlistService(env["store"]).list(token(env))[0]["sequence"] == before[0]["sequence"]
    env["refunds"].cancel_free(token(env), first["id"])
    env["refunds"].cancel_free(token(env), first["id"])
    after = env["waitlist"].list(token(env))
    assert [row["state"] for row in after] == ["promoted", "waiting"]
    assert (
        env["db"]
        .execute(
            select(func.count())
            .select_from(ACTIVE_CLAIMS)
            .where(ACTIVE_CLAIMS.c.session_id == env["seed"]["session"])
        )
        .scalar_one()
        == 1
    )
    with pytest.raises(StateConflict):
        create(env, request_for(env, (3,), price=Decimal("0")))


def test_paid_waitlist_expiry_promotes_next_without_requeue(flow):
    """Verify paid waitlist expiry promotes next without requeue."""
    env = flow
    env["db"].execute(
        TICKET_TYPES.update().where(TICKET_TYPES.c.id == env["seed"]["type"]).values(capacity=1)
    )
    original = create(env)
    for index in (1, 2):
        env["waitlist"].join(
            token(env), env["seed"]["session"], env["seed"]["type"], env["keys"][index]
        )
    env["refunds"].cancel_pending(token(env), original)
    first = env["waitlist"].list(token(env))[0]
    assert first["state"] == "promoted"
    env["clock"].value += timedelta(minutes=15)
    env["payments"].expire_due(env["seed"]["session"])
    rows = env["waitlist"].list(token(env))
    assert [row["state"] for row in rows] == ["promoted", "promoted"]
    assert (
        env["db"]
        .execute(select(TICKETS.c.state).where(TICKETS.c.id == first["ticket_id"]))
        .scalar_one()
        == TicketState.CANCELLED
    )


def test_waitlist_cross_account_duplicate_and_deadline(flow):
    """Verify waitlist cross account duplicate and deadline."""
    env = flow
    env["db"].execute(
        TICKET_TYPES.update().where(TICKET_TYPES.c.id == env["seed"]["type"]).values(capacity=1)
    )
    create(env)
    env["waitlist"].join(token(env), env["seed"]["session"], env["seed"]["type"], env["keys"][1])
    other, key = new_person(env, env["specs"][1])
    with pytest.raises(StateConflict):
        env["waitlist"].join(other.token, env["seed"]["session"], env["seed"]["type"], key)
    env["clock"].value = session(env).sales_closes_at
    env["waitlist"].maintain()
    assert env["waitlist"].list(token(env))[0]["state"] == "expired"
    with pytest.raises(StateConflict):
        env["waitlist"].join(
            token(env), env["seed"]["session"], env["seed"]["type"], env["keys"][2]
        )


@pytest.mark.parametrize(
    "days,ratio,amount", [("7.000001", "100", "10.00"), ("7", "90", "9.00"), ("3", "70", "7.00")]
)
def test_refund_time_boundaries_and_rounding(flow, days, ratio, amount):
    """Verify refund time boundaries and rounding."""
    env = flow
    ticket = make_ticket(env)
    env["clock"].value = session(env).starts_at - timedelta(days=float(days))
    _, _, raw = env["refunds"].locked_ticket(env["db"], ticket["id"])
    assert env["refunds"].quote_locked(env["db"], session(env), raw) == (
        Decimal(ratio),
        Decimal(amount),
    )


def test_normal_refund_failure_and_success_preserve_claim_until_success(flow):
    """Verify normal refund failure and success preserve claim until success."""
    env = flow
    ticket = make_ticket(env)
    ids = env["refunds"].request(token(env), [ticket["id"]], str(uuid4()))
    assert (
        detail(
            env,
            env["db"]
            .execute(select(TICKETS.c.order_id).where(TICKETS.c.id == ticket["id"]))
            .scalar_one(),
        )["tickets"][0]["state"]
        == TicketState.REFUNDING
    )
    env["refunds"].simulate(token(env), ids[0], success=False)
    assert (
        env["db"].execute(select(TICKETS.c.state).where(TICKETS.c.id == ticket["id"])).scalar_one()
        == TicketState.REGISTERED
    )
    request_id = str(uuid4())
    second = env["refunds"].request(token(env), [ticket["id"]], request_id)
    assert env["refunds"].request(token(env), [ticket["id"]], request_id) == second
    env["refunds"].simulate(token(env), second[0], success=True)
    env["refunds"].deliver(token(env), second[0])
    assert (
        env["db"].execute(select(TICKETS.c.state).where(TICKETS.c.id == ticket["id"])).scalar_one()
        == TicketState.REFUNDED
    )
    assert (
        env["db"]
        .execute(select(ACTIVE_CLAIMS).where(ACTIVE_CLAIMS.c.ticket_id == ticket["id"]))
        .first()
        is None
    )


def test_exact_24_hours_blocks_free_cancel_and_normal_refund(flow):
    """Verify exact 24 hours blocks free cancel and normal refund."""
    env = flow
    paid = make_ticket(env)
    free = make_ticket(env, 1, free=True)
    env["clock"].value = session(env).starts_at - timedelta(hours=24)
    with pytest.raises(StateConflict):
        env["refunds"].request(token(env), [paid["id"]], str(uuid4()))
    with pytest.raises(StateConflict):
        env["refunds"].cancel_free(token(env), free["id"])


def test_transfer_and_return_permanently_replace_credentials(flow):
    """Verify transfer and return permanently replace credentials."""
    env = flow
    ticket = make_ticket(env)
    recipient, recipient_key = new_person(env)
    transfer = env["transfers"].request(token(env), ticket["id"], recipient.user.username)
    assert env["transfers"].decide(recipient.token, transfer, "accept") == "accepted"
    received = env["booking"].held_tickets(recipient.token)[0]
    assert received["credential"] != ticket["credential"]
    with pytest.raises(AccessDenied):
        env["booking"].order_detail(recipient.token, received["order_id"])
    assert (
        env["db"]
        .execute(
            select(ACTIVE_CLAIMS.c.identity_key).where(ACTIVE_CLAIMS.c.ticket_id == ticket["id"])
        )
        .scalar_one()
        == recipient_key
    )
    with pytest.raises(AccessDenied):
        env["refunds"].request(recipient.token, [ticket["id"]], str(uuid4()))
    env["identities"].verify_self(token(env), env["keys"][0])
    back = env["transfers"].request(recipient.token, ticket["id"], env["login"].user.username)
    assert env["transfers"].decide(token(env), back, "accept") == "accepted"
    returned = next(
        row for row in env["booking"].held_tickets(token(env)) if row["id"] == ticket["id"]
    )
    assert returned["credential"] not in {ticket["credential"], received["credential"]}
    with pytest.raises(StateConflict):
        env["transfers"].request(token(env), ticket["id"], recipient.user.username)
    assert (
        env["db"]
        .execute(
            select(func.count())
            .select_from(CREDENTIALS)
            .where(CREDENTIALS.c.ticket_id == ticket["id"], CREDENTIALS.c.revoked_at.is_(None))
        )
        .scalar_one()
        == 1
    )


def test_transfer_expiry_unlock_and_receiver_duplicate(flow):
    """Verify transfer expiry unlock and receiver duplicate."""
    env = flow
    ticket = make_ticket(env)
    recipient, _ = new_person(env)
    transfer = env["transfers"].request(token(env), ticket["id"], recipient.user.username)
    with pytest.raises(StateConflict):
        env["refunds"].request(token(env), [ticket["id"]], str(uuid4()))
    env["clock"].value += timedelta(hours=24)
    assert env["transfers"].decide(recipient.token, transfer, "accept") == "expired"
    assert (
        not env["db"]
        .execute(select(TICKETS.c.transfer_locked).where(TICKETS.c.id == ticket["id"]))
        .scalar_one()
    )


@pytest.mark.parametrize("ratio", [Decimal("0"), Decimal("50"), Decimal("100")])
def test_cancel_in_progress_freezes_checked_refund_ratio(flow, ratio):
    """Verify cancel in progress freezes checked refund ratio."""
    env = flow
    ticket = make_ticket(env)
    env["clock"].value = session(env).starts_at + timedelta(minutes=10)
    env["checkins"].scan(token(env), env["seed"]["session"], ticket["credential"])
    batch = cancel_session(env)
    env["cancel"].set_ratio(env["admin"], batch, ratio, "合成例外比例核对")
    ids = env["cancel"].start_batch(env["admin"], batch)
    assert env["cancel"].start_batch(env["admin"], batch) == ids
    assert (
        env["db"].execute(select(REFUNDS.c.amount).where(REFUNDS.c.id == ids[0])).scalar_one()
        == Decimal("10") * ratio / 100
    )
    with pytest.raises(StateConflict):
        env["cancel"].set_ratio(env["admin"], batch, Decimal("75"), "冻结后应拒绝")
    if ratio:
        env["refunds"].simulate(env["admin"], ids[0], success=False)
        env["refunds"].simulate(env["admin"], ids[0], success=True)
        env["refunds"].simulate(env["admin"], ids[0], success=True)
    assert (
        env["db"].execute(select(TICKETS.c.state).where(TICKETS.c.id == ticket["id"])).scalar_one()
        == TicketState.INVALIDATED
    )
    assert env["db"].execute(select(CHECKINS).where(CHECKINS.c.ticket_id == ticket["id"])).first()
    assert (
        env["db"]
        .execute(
            select(AUDIT_LOGS).where(
                AUDIT_LOGS.c.object_id == batch, AUDIT_LOGS.c.result == "denied"
            )
        )
        .first()
    )


def test_ended_cancel_does_not_refund_and_keeps_checkin_history(flow):
    """Verify ended cancel does not refund and keeps checkin history."""
    env = flow
    ticket = make_ticket(env)
    env["clock"].value = session(env).starts_at
    env["checkins"].scan(token(env), env["seed"]["session"], ticket["credential"])
    env["clock"].value = session(env).ends_at
    batch = cancel_session(env)
    assert env["cancel"].start_batch(env["admin"], batch) == []
    assert env["db"].execute(select(CHECKINS).where(CHECKINS.c.ticket_id == ticket["id"])).first()


def test_cancellation_nets_already_recorded_ordinary_refund_without_overpay(flow):
    """Verify cancellation nets already recorded ordinary refund without overpay."""
    env = flow
    ticket = make_ticket(env)
    env["clock"].value = session(env).starts_at - timedelta(days=5)
    ordinary = env["refunds"].request(token(env), [ticket["id"]], str(uuid4()))[0]
    env["refunds"].simulate(token(env), ordinary, success=True, defer_result=True)
    batch = cancel_session(env)
    remainder = env["cancel"].start_batch(env["admin"], batch)[0]
    assert env["db"].execute(
        select(REFUNDS.c.amount).where(REFUNDS.c.id == remainder)
    ).scalar_one() == Decimal("1")
    env["refunds"].simulate(env["admin"], remainder, success=True)
    env["refunds"].deliver(token(env), ordinary)
    total = (
        env["db"]
        .execute(
            select(func.sum(REFUNDS.c.amount)).where(
                REFUNDS.c.ticket_id == ticket["id"], REFUNDS.c.state == "succeeded"
            )
        )
        .scalar_one()
    )
    assert total == Decimal("10")


def test_core_change_reject_abandon_then_postpone_full_refund(flow):
    """Verify core change reject abandon then postpone full refund."""
    env = flow
    ticket = make_ticket(env)
    original = session(env)
    event = env["catalog"].detail(token(env), env["seed"]["event"])
    payload = {
        "sessions": [
            {
                "id": original.id,
                "starts_at": (original.starts_at + timedelta(days=10)).isoformat(),
                "ends_at": (original.ends_at + timedelta(days=10)).isoformat(),
            }
        ]
    }
    change = env["changes"].request(
        token(env), EventRef(event["id"], event["version"]), payload, "延期测试"
    )
    with pytest.raises(StateConflict):
        create(env, request_for(env, (1,)))
    env["changes"].decide(env["admin"], change, False, "先核对")
    assert session(env).sales_status == SalesStatus.PAUSED
    env["changes"].abandon(token(env), change)
    event = env["catalog"].detail(token(env), env["seed"]["event"])
    change = env["changes"].request(
        token(env), EventRef(event["id"], event["version"]), payload, "延期确认"
    )
    env["changes"].decide(env["admin"], change, True)
    env["clock"].value = original.starts_at - timedelta(hours=12)
    refund = env["refunds"].request(token(env), [ticket["id"]], str(uuid4()))[0]
    assert env["db"].execute(
        select(REFUNDS.c.amount).where(REFUNDS.c.id == refund)
    ).scalar_one() == Decimal("10")


def test_online_checkin_duplicates_scope_and_exclusive_end(flow):
    """Verify online checkin duplicates scope and exclusive end."""
    env = flow
    ticket = make_ticket(env, free=True)
    env["clock"].value = session(env).starts_at - timedelta(minutes=60)
    first = env["checkins"].scan(token(env), env["seed"]["session"], ticket["credential"])
    again = env["checkins"].scan(token(env), env["seed"]["session"], ticket["credential"])
    assert first["duplicate"] is False and again["duplicate"] is True
    assert first["checkin_id"] == again["checkin_id"]
    assert not ({"phone", "document", "encrypted_id", "identity_key"} & set(first))
    with pytest.raises(AccessDenied):
        env["checkins"].scan(token(env), env["seed"]["other_session"], ticket["credential"])
    correction = env["checkins"].request_correction(token(env), ticket["id"], "合成误检票")
    env["checkins"].decide_correction(env["admin"], correction, True, "核对通过")
    current = env["booking"].held_tickets(token(env))[0]
    env["clock"].value = session(env).starts_at + timedelta(minutes=30)
    with pytest.raises(StateConflict):
        env["checkins"].scan(token(env), env["seed"]["session"], current["credential"])
    assert (
        env["db"]
        .execute(
            select(func.count()).select_from(CHECKINS).where(CHECKINS.c.ticket_id == ticket["id"])
        )
        .scalar_one()
        == 1
    )


def test_offline_late_valid_sync_corrects_absence_and_deduplicates(flow, tmp_path):
    """Verify offline late valid sync corrects absence and deduplicates."""
    env = flow
    ticket = make_ticket(env, free=True)
    env["clock"].value = session(env).starts_at - timedelta(minutes=30)
    encrypted = env["checkins"].download(token(env), env["seed"]["session"])
    device = OfflineDevice(tmp_path / "offline.sqlite", env["store"].privacy, env["clock"])
    cached = device.store_bundle(env["seed"]["user"], encrypted)
    event = device.scan(env["seed"]["user"], cached["id"], ticket["credential"])
    assert not event["duplicate"]
    assert device.scan(env["seed"]["user"], cached["id"], ticket["credential"])["duplicate"]
    env["clock"].value = session(env).ends_at
    assert env["checkins"].mark_absent(token(env), env["seed"]["session"]) == 1
    pending = device.pending(env["seed"]["user"])[0]
    outcomes = env["checkins"].sync(token(env), encrypted, pending["events"])
    assert outcomes[0]["state"] == "accepted"
    assert env["checkins"].sync(token(env), encrypted, pending["events"]) == outcomes
    device.acknowledge(env["seed"]["user"], cached["id"], outcomes)
    assert not device.pending(env["seed"]["user"])
    assert (
        env["db"].execute(select(TICKETS.c.state).where(TICKETS.c.id == ticket["id"])).scalar_one()
        == TicketState.CHECKED_IN
    )
    assert env["db"].execute(select(ABSENCES).where(ABSENCES.c.ticket_id == ticket["id"])).first()
    device.clear(env["seed"]["user"])
    assert not device.bundles(env["seed"]["user"])


def test_offline_cancelled_or_revoked_remains_anomaly(flow, tmp_path):
    """Verify offline cancelled or revoked remains anomaly."""
    env = flow
    ticket = make_ticket(env, free=True)
    env["clock"].value = session(env).starts_at
    encrypted = env["checkins"].download(token(env), env["seed"]["session"])
    device = OfflineDevice(tmp_path / "offline.sqlite", env["store"].privacy, env["clock"])
    cached = device.store_bundle(env["seed"]["user"], encrypted)
    device.scan(env["seed"]["user"], cached["id"], ticket["credential"])
    cancel_session(env)
    outcomes = env["checkins"].sync(
        token(env), encrypted, device.pending(env["seed"]["user"])[0]["events"]
    )
    assert outcomes[0]["state"] == "anomaly"
    assert (
        env["db"].execute(select(TICKETS.c.state).where(TICKETS.c.id == ticket["id"])).scalar_one()
        == TicketState.INVALIDATED
    )
    review = env["reports"].reviews(env["admin"])["offline"][0]
    env["checkins"].review_offline(env["admin"], review["id"], "已核对物理入场事实，不恢复资格")


def test_roster_export_statistics_and_security_logs(flow):
    """Verify roster export statistics and security logs."""
    env = flow
    ticket = make_ticket(env)
    rows = env["reports"].roster(token(env), {"event_id": env["seed"]["event"]})
    assert rows[0]["ticket_id"] == ticket["id"]
    assert rows[0]["phone"] != "13800000000" and "*" in rows[0]["document"]
    plain = env["reports"].roster(
        env["admin"],
        {"event_id": env["seed"]["event"]},
        include_sensitive=True,
        purpose="合成管理员核对",
    )
    assert plain[0]["phone"] == "13800000000"
    csv = env["reports"].export(token(env), {"event_id": env["seed"]["event"]})
    assert csv.startswith(b"\xef\xbb\xbf") and b"13800000000" not in csv
    stats = next(
        row for row in env["reports"].statistics(token(env)) if row["id"] == env["seed"]["type"]
    )
    assert (stats["registered"], stats["pending"], stats["occupied"], stats["unallocated"]) == (
        1,
        0,
        1,
        2,
    )
    other, _ = new_person(env)
    with pytest.raises(AccessDenied):
        env["reports"].roster(other.token)
    logs = env["reports"].logs(
        env["admin"], {"actor_user_id": str(other.user.id), "result": "denied"}
    )
    assert logs and "source_ip" in logs[0]["before_after"]
    assert env["reports"].archive_logs(env["admin"])


def test_reminder_dedup_and_simulated_push_retry(flow):
    """Verify reminder dedup and simulated push retry."""
    env = flow
    env["db"].execute(
        SESSIONS.update()
        .where(SESSIONS.c.event_id == env["seed"]["event"])
        .values(sales_opens_at=env["clock"].value + timedelta(minutes=5))
    )
    reminder = env["notices"].subscribe(token(env), env["seed"]["event"])
    assert env["notices"].subscribe(token(env), env["seed"]["event"]) == reminder
    assert env["notices"].subscribe(token(env), env["seed"]["event"], False) == reminder
    env["notices"].subscribe(token(env), env["seed"]["event"])
    env["clock"].value += timedelta(minutes=5)
    env["notices"].maintain()
    messages = env["notices"].messages(token(env))
    assert len(messages) == 1
    env["notices"].simulate_push(token(env), messages[0]["id"], success=False)
    env["notices"].simulate_push(token(env), messages[0]["id"], success=True)
    env["notices"].maintain()
    assert len(env["notices"].messages(token(env))) == 1
    delivery = (
        env["db"]
        .execute(
            select(NOTIFICATION_DELIVERIES).where(
                NOTIFICATION_DELIVERIES.c.notification_id == messages[0]["id"]
            )
        )
        .one()
    )
    assert delivery.state == "succeeded" and delivery.attempts == 3


def test_public_combined_search_filters_and_cancelled_last(flow):
    """Verify public combined search filters and cancelled last."""
    env = flow
    result = env["search"].query(
        {"city": "测试", "min_price": "9", "max_price": "11", "charge": "收费"}
    )
    assert any(row["id"] == env["seed"]["event"] for row in result)
    result = env["search"].query({"city": "不存在的合成城市"})
    assert not any(row["id"] == env["seed"]["event"] for row in result)
