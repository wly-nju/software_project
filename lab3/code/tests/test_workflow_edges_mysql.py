"""Boundary and conflict checks complement the normal all-module scenarios."""

from datetime import timedelta
from decimal import Decimal
from http.client import HTTPConnection
import json
from threading import Thread
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from test_workflows_mysql import (  # pytest discovers the imported named fixtures.
    booking_fixture,
    workflow_fixture,
    cancel_session,
    make_ticket,
    new_person,
    session,
    token,
)
from test_booking_mysql import create, request_for
from ticketing.api import LocalServer
from ticketing.application.booking import BookingItem, BookingRequest
from ticketing.application.catalog import EventRef
from ticketing.application.checkins import CheckinService
from ticketing.application.context import AccessDenied
from ticketing.application.identities import SpectatorInput
from ticketing.domain.access import Role
from ticketing.domain.catalog import EventStatus
from ticketing.domain.common import StateConflict
from ticketing.domain.orders import PaymentState, TicketState
from ticketing.application.payments import PaymentRequest
from ticketing.infrastructure.offline import OfflineDevice
from ticketing.infrastructure.tables import (
    AUDIT_LOGS,
    EVENTS,
    PAYMENTS,
    REFUNDS,
    ROLE_GRANTS,
    SESSION_SEATS,
    SESSION_ZONES,
    SESSIONS,
    TICKETS,
    TICKET_TYPES,
)
from ticketing.infrastructure.tables.workflows import CHECKINS, SESSION_POLICIES, REFUND_BATCHES
from ticketing.application.runtime import Services
from ticketing.application.context import write_audit

pytestmark = pytest.mark.mysql
__all__ = ["booking_fixture", "workflow_fixture"]


def event_ref(env):
    """Event ref."""
    row = env["catalog"].detail(token(env), env["seed"]["event"])
    return EventRef(row["id"], row["version"])


@pytest.mark.parametrize("legacy_batch", [False, True], ids=["new-batch", "legacy-batch"])
def test_other_cause_in_progress_cancellation_fully_refunds_checked_paid_ticket(flow, legacy_batch):
    """Both new and legacy unstarted batches refund a checked paid ticket in full."""
    env = flow
    ticket = make_ticket(env)
    env["clock"].value = session(env).starts_at
    env["checkins"].scan(token(env), env["seed"]["session"], ticket["credential"])
    batch = env["cancel"].direct(
        env["admin"],
        env["seed"]["event"],
        env["seed"]["session"],
        "其他原因取消仍全额退款",
        "other",
    )[0]
    if legacy_batch:
        env["db"].execute(
            REFUND_BATCHES.update()
            .where(REFUND_BATCHES.c.id == batch)
            .values(checked_ratio=Decimal("0"))
        )
    with pytest.raises(StateConflict, match="全额退款"):
        env["cancel"].set_ratio(env["admin"], batch, Decimal("50"), "尝试下调比例")
    refunds = env["cancel"].start_batch(env["admin"], batch)
    assert len(refunds) == 1
    assert env["cancel"].start_batch(env["admin"], batch) == refunds
    assert (
        env["db"]
        .execute(select(REFUND_BATCHES.c.checked_ratio).where(REFUND_BATCHES.c.id == batch))
        .scalar_one()
        == Decimal("100.00")
    )
    env["refunds"].simulate(env["admin"], refunds[0], success=False)
    env["refunds"].simulate(env["admin"], refunds[0], success=True)
    amount, state, account = env["db"].execute(
        select(REFUNDS.c.amount, REFUNDS.c.state, PAYMENTS.c.original_account)
        .join(PAYMENTS, PAYMENTS.c.id == REFUNDS.c.payment_id)
        .where(REFUNDS.c.ticket_id == ticket["id"])
    ).one()
    assert (amount, state) == (Decimal("10.00"), "succeeded")
    assert account == f"SIM-USER:{env['seed']['user']}"
    assert (
        env["db"].execute(select(TICKETS.c.state).where(TICKETS.c.id == ticket["id"])).scalar_one()
        == TicketState.INVALIDATED
    )


@pytest.mark.parametrize("seconds_late", [0, 1], ids=["at-deadline", "after-deadline"])
def test_offline_sync_deadline_keeps_expired_scans_for_review(flow, tmp_path, seconds_late):
    """Exactly 24 hours is accepted; a later upload reaches review without effective check-in."""
    env = flow
    ticket = make_ticket(env, free=True)
    scene = session(env)
    env["clock"].value = scene.starts_at
    device = OfflineDevice(tmp_path / "deadline.sqlite", env["store"].privacy, env["clock"])
    encrypted = env["checkins"].download(token(env), scene.id)
    cached = device.store_bundle(env["seed"]["user"], encrypted)
    device.scan(env["seed"]["user"], cached["id"], ticket["credential"])
    env["clock"].value = scene.ends_at + timedelta(hours=24, seconds=seconds_late)
    pending = device.pending(env["seed"]["user"])[0]
    [outcome] = env["checkins"].sync(token(env), encrypted, pending["events"])
    checkin = env["db"].execute(
        select(CHECKINS.c.id).where(CHECKINS.c.ticket_id == ticket["id"], CHECKINS.c.effective)
    ).first()
    if seconds_late:
        assert outcome["state"] == "anomaly" and "超过" in outcome["reason"]
        assert checkin is None
        reviews = env["reports"].reviews(env["admin"])["offline"]
        assert any(row["ticket_id"] == ticket["id"] for row in reviews)
    else:
        assert outcome["state"] == "accepted" and checkin is not None


def test_waitlist_batch_accepts_more_than_four_people_and_recovers_original_sequence(flow):
    """The four-person purchase rule must not truncate a batch of independent queue entries."""
    env = flow
    env["db"].execute(
        TICKET_TYPES.update().where(TICKET_TYPES.c.id == env["seed"]["type"]).values(capacity=1)
    )
    create(env)
    keys = list(env["keys"][1:])
    for index in range(2):
        keys.append(
            env["identities"].add(
                token(env),
                SpectatorInput("合成批量候补" + str(index), "DEMO-" + uuid4().hex, "13800000000"),
            )
        )
    results = env["waitlist"].join_many(
        token(env), env["seed"]["session"], env["seed"]["type"], keys
    )
    assert len(results) == 5 and all(row["success"] for row in results)
    original = [row["entry_id"] for row in results]
    repeated = env["waitlist"].join_many(
        token(env), env["seed"]["session"], env["seed"]["type"], keys + ["f" * 64, keys[0]]
    )
    assert [row["entry_id"] for row in repeated[:5]] == original
    assert len(repeated) == 6 and not repeated[-1]["success"]
    assert len(env["waitlist"].list(token(env))) == 5


def test_seated_capacity_100_with_80_claims_can_reduce_to_90_without_deleting_history(flow):
    """Sale capacity may fall below physical seating while all eighty active seats survive."""
    env = flow
    scene_id, type_id, zone_id = (env["seed"][key] for key in ("session", "type", "zone"))
    env["db"].execute(SESSIONS.update().where(SESSIONS.c.id == scene_id).values(capacity=100))
    env["db"].execute(
        SESSION_ZONES.update().where(SESSION_ZONES.c.id == zone_id).values(capacity=100)
    )
    env["db"].execute(
        TICKET_TYPES.update()
        .where(TICKET_TYPES.c.id == type_id)
        .values(capacity=100, rules={"seat_required": True})
    )
    seats = [env["seed"]["seat"]]
    for number in range(2, 101):
        identifier = str(uuid4())
        env["db"].execute(
            SESSION_SEATS.insert().values(
                id=identifier, session_id=scene_id, zone_id=zone_id, label=f"A{number:03}"
            )
        )
        seats.append(identifier)
    keys = list(env["keys"])
    while len(keys) < 80:
        keys.append(
            env["identities"].add(
                token(env), SpectatorInput("合成容量观演人", "DEMO-" + uuid4().hex, "13800000000")
            )
        )
    for offset in range(0, 80, 4):
        order_id = create(
            env,
            BookingRequest(
                str(uuid4()),
                scene_id,
                tuple(
                    BookingItem(keys[index], type_id, Decimal("10"), seats[index])
                    for index in range(offset, offset + 4)
                ),
            ),
        )
        env["payments"].simulate(
            token(env), PaymentRequest(str(uuid4()), order_id, PaymentState.SUCCEEDED)
        )
    change = env["changes"].request(
        token(env),
        event_ref(env),
        {
            "sessions": [{"id": scene_id, "capacity": 90}],
            "ticket_types": [{"id": type_id, "capacity": 90}],
        },
        "80人已占位时将可售容量从100降至90",
    )
    env["changes"].decide(env["admin"], change, True)
    assert (
        env["db"]
        .execute(
            select(SESSION_POLICIES.c.venue_capacity).where(
                SESSION_POLICIES.c.session_id == scene_id
            )
        )
        .scalar_one()
        == 100
    )
    assert (
        env["db"]
        .execute(
            select(func.count())
            .select_from(SESSION_SEATS)
            .where(SESSION_SEATS.c.session_id == scene_id)
        )
        .scalar_one()
        == 100
    )
    scene = next(
        row
        for row in env["reports"].statistics(token(env), env["seed"]["event"])
        if row["id"] == "session:" + scene_id
    )
    assert scene["occupied"] == 80 and scene["unallocated"] == 10 and scene["sellable"] == 10
    with pytest.raises(StateConflict):
        env["changes"].request(
            token(env),
            event_ref(env),
            {
                "sessions": [{"id": scene_id, "capacity": 70}],
                "ticket_types": [{"id": type_id, "capacity": 70}],
            },
            "不得低于80个既有占位",
        )


def test_network_recovery_automatically_uploads_only_logged_in_owner_queue(flow, tmp_path):
    """Paused demonstration queues resume automatically under current authenticated ownership."""
    env = flow
    ticket = make_ticket(env, free=True)
    env["clock"].value = session(env).starts_at
    device = OfflineDevice(tmp_path / "auto.sqlite", env["store"].privacy, env["clock"])
    encrypted = env["checkins"].download(token(env), env["seed"]["session"])
    cached = device.store_bundle(env["seed"]["user"], encrypted)
    device.scan(env["seed"]["user"], cached["id"], ticket["credential"])
    runtime = SimpleNamespace(
        auth=env["auth"], store=env["store"], device=device, checkins=env["checkins"]
    )
    runtime.sync_offline = lambda value: Services.sync_offline(runtime, value)
    device.sync_paused = True
    assert Services.recover_offline(runtime) == 0
    device.sync_paused = False
    assert Services.recover_offline(runtime) == 1
    assert Services.recover_offline(runtime) == 0 and not device.pending(env["seed"]["user"])
    row = env["db"].execute(select(AUDIT_LOGS).where(AUDIT_LOGS.c.action == "offline.synced")).one()
    assert row.actor_user_id is None and row.actor_role == "system"


def test_export_scope_cannot_be_bypassed_with_only_a_foreign_session_or_type_id(flow):
    """Uniform rejection does not disclose whether an unowned identifier actually exists."""
    for field in ("session_id", "ticket_type_id"):
        with pytest.raises(AccessDenied):
            flow["reports"].roster(token(flow), {field: str(uuid4())})


def test_persisted_audit_redacts_accidental_sensitive_free_text(flow):
    """Sensitive fields and copied full QR tokens must not enter normal or archived audit text."""
    actor = flow["auth"].current(token(flow)).user
    identifier = str(uuid4())
    credential = str(uuid4()) + "." + "A" * 43
    with flow["store"].database.transaction() as connection:
        write_audit(
            connection,
            actor,
            "test.redaction",
            identifier,
            details={
                "phone": "13800000000",
                "document": "123456789012345678",
                "credential": credential,
            },
            reason="误填13800000000、123456789012345678以及" + credential,
        )
    row = flow["db"].execute(select(AUDIT_LOGS).where(AUDIT_LOGS.c.object_id == identifier)).one()
    serialized = str(row.before_after) + str(row.reason)
    assert (
        "13800000000" not in serialized
        and "123456789012345678" not in serialized
        and credential not in serialized
    )


def test_public_cache_invalidates_on_committed_business_audit_and_exact_time_boundary(flow):
    """Caching may reduce reads, but must reflect inventory writes, pauses and time boundaries."""
    env = flow

    def available():
        return next(row for row in env["search"].query() if row["id"] == env["seed"]["event"])

    assert available()["available"] == 6
    order_id = create(env)
    assert available()["available"] == 5
    env["refunds"].cancel_pending(token(env), order_id)
    assert available()["available"] == 6
    env["clock"].value = session(env).sales_closes_at - timedelta(microseconds=1)
    assert available()["display_status"] == "售票中"
    env["clock"].value += timedelta(microseconds=1)
    assert available()["available"] == 0 and available()["display_status"] == "即将开演"


def test_cached_public_activity_stays_visible_but_unsaleable_after_full_cancellation(flow):
    """Cancellation must invalidate cached availability and preserve public historical display."""
    env = flow
    assert any(row["id"] == env["seed"]["event"] for row in env["search"].query())
    request = env["cancel"].request(token(env), env["seed"]["event"], None, "全活动取消核对")
    env["cancel"].decide(env["admin"], request, True)
    row = next(row for row in env["search"].query() if row["id"] == env["seed"]["event"])
    assert row["display_status"] == "已取消" and row["available"] == 0


def test_statistics_include_type_session_activity_without_double_counting_reminders(flow):
    """Aggregate levels preserve child-ticket counts and separate reminder subscriptions."""
    env = flow
    make_ticket(env)
    rows = env["reports"].statistics(token(env), env["seed"]["event"])
    aggregate = next(row for row in rows if row["id"] == "event:" + env["seed"]["event"])
    assert (
        aggregate["capacity"] == 6 and aggregate["registered"] == 1 and aggregate["occupied"] == 1
    )
    assert aggregate["unallocated"] == 5 and aggregate["reminder_subscriptions"] == 0


def test_waitlist_gets_first_empty_seat_by_label(flow):
    """Verify waitlist gets first empty seat by label."""
    env = flow
    env["db"].execute(
        TICKET_TYPES.update()
        .where(TICKET_TYPES.c.id == env["seed"]["type"])
        .values(capacity=2, price=Decimal("0"), rules={"seat_required": True})
    )
    second = str(uuid4())
    env["db"].execute(
        SESSION_SEATS.insert().values(
            id=second, session_id=env["seed"]["session"], zone_id=env["seed"]["zone"], label="A02"
        )
    )
    make_ticket(env, 0, free=True, seat=second)
    first_seat = make_ticket(env, 1, free=True, seat=env["seed"]["seat"])
    entry = env["waitlist"].join(
        token(env), env["seed"]["session"], env["seed"]["type"], env["keys"][2]
    )
    env["refunds"].cancel_free(token(env), first_seat["id"])
    row = next(row for row in env["waitlist"].list(token(env)) if row["id"] == entry)
    seat = (
        env["db"]
        .execute(select(TICKETS.c.seat_id).where(TICKETS.c.id == row["ticket_id"]))
        .scalar_one()
    )
    assert seat == env["seed"]["seat"]


def test_capacity_increase_promotes_waiter_before_new_purchase(flow):
    """Verify capacity increase promotes waiter before new purchase."""
    env = flow
    env["db"].execute(
        TICKET_TYPES.update().where(TICKET_TYPES.c.id == env["seed"]["type"]).values(capacity=1)
    )
    create(env)
    entry = env["waitlist"].join(
        token(env), env["seed"]["session"], env["seed"]["type"], env["keys"][1]
    )
    change = env["changes"].request(
        token(env),
        event_ref(env),
        {"ticket_types": [{"id": env["seed"]["type"], "capacity": 2}]},
        "增加已确认容量",
    )
    env["changes"].decide(env["admin"], change, True)
    assert (
        next(row for row in env["waitlist"].list(token(env)) if row["id"] == entry)["state"]
        == "promoted"
    )
    with pytest.raises(StateConflict):
        create(env, request_for(env, (2,)))


def test_capacity_lower_bound_and_price_snapshot(flow):
    """Verify capacity lower bound and price snapshot."""
    env = flow
    ticket = make_ticket(env)
    invalid = {"sessions": [{"id": session(env).id, "capacity": 0}]}
    with pytest.raises(StateConflict):
        env["changes"].request(token(env), event_ref(env), invalid, "低于占位应拒绝")
    payload = {
        "sessions": [{"id": session(env).id, "capacity": 1}],
        "zones": [{"id": env["seed"]["zone"], "capacity": 1}],
        "ticket_types": [{"id": env["seed"]["type"], "capacity": 1, "price": "20"}],
    }
    change = env["changes"].request(token(env), event_ref(env), payload, "等于占位的合法下调")
    env["changes"].decide(env["admin"], change, True)
    stored = env["db"].execute(select(TICKETS).where(TICKETS.c.id == ticket["id"])).one()
    assert stored.paid_price == Decimal("10") and stored.rule_snapshot["price"].startswith("10")
    refund = env["refunds"].request(token(env), [ticket["id"]], str(uuid4()))[0]
    assert env["db"].execute(
        select(REFUNDS.c.amount).where(REFUNDS.c.id == refund)
    ).scalar_one() == Decimal("10")


def test_existing_pending_order_can_pay_original_price_during_core_pause(flow):
    """Verify existing pending order can pay original price during core pause."""
    env = flow
    order_id = create(env)
    change = env["changes"].request(
        token(env),
        event_ref(env),
        {"ticket_types": [{"id": env["seed"]["type"], "price": "20"}]},
        "改价需审核",
    )
    env["payments"].simulate(
        token(env), PaymentRequest(str(uuid4()), order_id, PaymentState.SUCCEEDED)
    )
    stored = env["db"].execute(select(TICKETS).where(TICKETS.c.order_id == order_id)).one()
    assert stored.state == TicketState.REGISTERED and stored.paid_price == Decimal("10")
    env["changes"].abandon(token(env), change)


def test_free_reapplication_creates_new_history_and_historical_type_cannot_be_deleted(flow):
    """Verify free reapplication creates new history and historical type cannot be deleted."""
    env = flow
    first = make_ticket(env, free=True)
    env["refunds"].cancel_free(token(env), first["id"])
    second = make_ticket(env, free=True)
    assert first["id"] != second["id"]
    assert (
        env["db"].execute(select(TICKETS.c.state).where(TICKETS.c.id == first["id"])).scalar_one()
        == TicketState.CANCELLED
    )
    env["db"].execute(
        EVENTS.update().where(EVENTS.c.id == env["seed"]["event"]).values(status=EventStatus.DRAFT)
    )
    with pytest.raises(StateConflict):
        env["changes"].apply_draft(
            token(env), event_ref(env), {"remove_types": [env["seed"]["type"]]}
        )


def test_multi_ticket_refund_rejects_entire_application_when_one_ticket_is_unpaid(flow):
    """Verify multi ticket refund rejects entire application when one ticket is unpaid."""
    env = flow
    first = make_ticket(env)
    order_id = create(env, request_for(env, (1,)))
    unpaid = (
        env["db"].execute(select(TICKETS.c.id).where(TICKETS.c.order_id == order_id)).scalar_one()
    )
    with pytest.raises(StateConflict):
        env["refunds"].request(token(env), [first["id"], unpaid], str(uuid4()))
    assert (
        env["db"].execute(select(TICKETS.c.state).where(TICKETS.c.id == first["id"])).scalar_one()
        == TicketState.REGISTERED
    )
    assert (
        not env["db"]
        .execute(select(REFUNDS).where(REFUNDS.c.ticket_id.in_([first["id"], unpaid])))
        .first()
    )


def test_recipient_purchase_after_transfer_start_blocks_acceptance_until_released(flow):
    """Verify recipient purchase after transfer start blocks acceptance until released."""
    env = flow
    ticket = make_ticket(env)
    recipient, key = new_person(env)
    transfer = env["transfers"].request(token(env), ticket["id"], recipient.user.username)
    request = BookingRequest(
        str(uuid4()),
        env["seed"]["session"],
        (BookingItem(key, env["seed"]["type"], Decimal("10")),),
    )
    order_id = env["booking"].create_order(recipient.token, request)
    with pytest.raises(StateConflict):
        env["transfers"].decide(recipient.token, transfer, "accept")
    env["refunds"].cancel_pending(recipient.token, order_id)
    assert env["transfers"].decide(recipient.token, transfer, "accept") == "accepted"
    env["clock"].value = session(env).starts_at
    with pytest.raises(StateConflict):
        env["checkins"].scan(token(env), env["seed"]["session"], ticket["credential"])


def test_transfer_cutoff_is_earlier_than_twenty_four_hours(flow):
    """Verify transfer cutoff is earlier than twenty four hours."""
    env = flow
    ticket = make_ticket(env)
    now = env["clock"].value
    env["db"].execute(
        SESSIONS.update()
        .where(SESSIONS.c.id == env["seed"]["session"])
        .values(starts_at=now + timedelta(minutes=40), ends_at=now + timedelta(hours=2))
    )
    recipient, _ = new_person(env)
    transfer = env["transfers"].request(token(env), ticket["id"], recipient.user.username)
    env["clock"].value += timedelta(minutes=10)
    assert env["transfers"].decide(recipient.token, transfer, "accept") == "expired"
    with pytest.raises(StateConflict):
        env["transfers"].request(token(env), ticket["id"], recipient.user.username)


def test_single_session_cancellation_does_not_touch_other_session(flow):
    """Verify single session cancellation does not touch other session."""
    env = flow
    main = make_ticket(env)
    request = BookingRequest(
        str(uuid4()),
        env["seed"]["other_session"],
        (BookingItem(env["keys"][1], env["seed"]["other_type"], Decimal("10")),),
    )
    other_order = env["booking"].create_order(token(env), request)
    cancel_session(env)
    assert (
        env["db"].execute(select(TICKETS.c.state).where(TICKETS.c.id == main["id"])).scalar_one()
        == TicketState.INVALIDATED
    )
    assert (
        env["db"]
        .execute(select(TICKETS.c.state).where(TICKETS.c.order_id == other_order))
        .scalar_one()
        == TicketState.PENDING_PAYMENT
    )


def test_offline_two_devices_record_one_effective_checkin_and_one_anomaly(flow, tmp_path):
    """Verify offline two devices record one effective checkin and one anomaly."""
    env = flow
    ticket = make_ticket(env, free=True)
    env["clock"].value = session(env).starts_at
    bundle = env["checkins"].download(token(env), env["seed"]["session"])
    devices = [
        OfflineDevice(tmp_path / f"device{i}.sqlite", env["store"].privacy, env["clock"])
        for i in range(2)
    ]
    states = []
    for device in devices:
        info = device.store_bundle(env["seed"]["user"], bundle)
        device.scan(env["seed"]["user"], info["id"], ticket["credential"])
        result = env["checkins"].sync(
            token(env), bundle, device.pending(env["seed"]["user"])[0]["events"]
        )
        states.append(result[0]["state"])
    assert states == ["accepted", "anomaly"]
    assert (
        env["db"]
        .execute(
            select(func.count())
            .select_from(CHECKINS)
            .where(CHECKINS.c.ticket_id == ticket["id"], CHECKINS.c.effective.is_(True))
        )
        .scalar_one()
        == 1
    )


def test_interrupted_offline_upload_replays_committed_events_once(flow, tmp_path, monkeypatch):
    """Verify interrupted offline upload replays committed events once."""
    env = flow
    tickets = [make_ticket(env, i, free=True) for i in (0, 1)]
    env["clock"].value = session(env).starts_at
    encrypted = env["checkins"].download(token(env), env["seed"]["session"])
    device = OfflineDevice(tmp_path / "device.sqlite", env["store"].privacy, env["clock"])
    info = device.store_bundle(env["seed"]["user"], encrypted)
    for ticket in tickets:
        device.scan(env["seed"]["user"], info["id"], ticket["credential"])
    events = device.pending(env["seed"]["user"])[0]["events"]
    original = env["checkins"].record_locked
    calls = []

    def interrupted(*args):
        """Interrupted."""
        calls.append(True)
        if len(calls) == 2:
            raise RuntimeError("synthetic-upload-interruption")
        return original(*args)

    monkeypatch.setattr(env["checkins"], "record_locked", interrupted)
    with pytest.raises(RuntimeError):
        env["checkins"].sync(token(env), encrypted, events)
    restarted = CheckinService(env["store"])
    assert all(row["state"] == "accepted" for row in restarted.sync(token(env), encrypted, events))
    assert (
        env["db"]
        .execute(
            select(func.count())
            .select_from(CHECKINS)
            .where(CHECKINS.c.ticket_id.in_([ticket["id"] for ticket in tickets]))
        )
        .scalar_one()
        == 2
    )


def test_offline_revocation_is_recorded_as_anomaly_and_missing_authority_blocks_new_download(
    flow, tmp_path
):
    """Verify offline revocation is recorded as anomaly and missing authority blocks new download."""
    env = flow
    ticket = make_ticket(env, free=True)
    env["clock"].value = session(env).starts_at
    encrypted = env["checkins"].download(token(env), env["seed"]["session"])
    device = OfflineDevice(tmp_path / "device.sqlite", env["store"].privacy, env["clock"])
    info = device.store_bundle(env["seed"]["user"], encrypted)
    device.scan(env["seed"]["user"], info["id"], ticket["credential"])
    env["db"].execute(
        ROLE_GRANTS.delete().where(
            ROLE_GRANTS.c.user_id == env["seed"]["user"], ROLE_GRANTS.c.role == Role.CHECKER
        )
    )
    with pytest.raises(AccessDenied):
        env["checkins"].download(token(env), env["seed"]["session"])
    result = env["checkins"].sync(
        token(env), encrypted, device.pending(env["seed"]["user"])[0]["events"]
    )
    assert result[0]["state"] == "anomaly" and "撤销" in result[0]["reason"]


def test_approved_absence_correction_after_end_is_not_immediately_undone(flow):
    """Verify approved absence correction after end is not immediately undone."""
    env = flow
    ticket = make_ticket(env, free=True)
    env["clock"].value = session(env).ends_at
    env["checkins"].mark_absent(token(env), env["seed"]["session"])
    request = env["checkins"].request_correction(token(env), ticket["id"], "合成缺席误标")
    env["checkins"].decide_correction(env["admin"], request, True, "已核对")
    assert env["checkins"].mark_due() == 0
    assert (
        env["db"].execute(select(TICKETS.c.state).where(TICKETS.c.id == ticket["id"])).scalar_one()
        == TicketState.REGISTERED
    )


def test_loopback_http_uses_real_services_and_returns_403_for_foreign_order(flow):
    """Verify loopback http uses real services and returns 403 for foreign order."""
    env = flow
    services = SimpleNamespace(
        auth=env["auth"],
        search=env["search"],
        booking=env["booking"],
        waitlist=env["waitlist"],
        transfers=env["transfers"],
        notifications=env["notices"],
        refunds=env["refunds"],
        checkins=env["checkins"],
        reports=env["reports"],
    )
    server = LocalServer(services, 0)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def request(method, path, payload=None, bearer=""):
        """Request."""
        client = HTTPConnection("127.0.0.1", server.server_port, timeout=4)
        try:
            headers = {"Content-Type": "application/json", "Authorization": "Bearer " + bearer}
            client.request(
                method, path, json.dumps(payload) if payload is not None else None, headers
            )
            response = client.getresponse()
            return response.status, json.loads(response.read())
        finally:
            client.close()

    try:
        code, data = request("GET", "/api/events")
        assert code == 200 and data["ok"]
        code, _ = request("GET", "/api/orders")
        assert code == 403
        order_id = create(env)
        other, _ = new_person(env)
        code, _ = request("GET", "/api/orders/" + order_id, bearer=other.token)
        assert code == 403
        code, _ = request("GET", "/api/orders/" + order_id, bearer=token(env))
        assert code == 200
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
