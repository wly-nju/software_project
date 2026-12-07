"""Unit tests for the service's ordinary refund quotation and postponement rules."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy.engine import Connection

from ticketing.application.refunds import RefundService
from ticketing.domain.common import StateConflict


NOW = datetime(2026, 12, 7, 12, tzinfo=timezone.utc)
DAY = timedelta(days=1)
TICK = timedelta(microseconds=1)
POSTPONED = NOW - 2 * DAY


@pytest.fixture
def quote():
    """Run the real quotation with a fixed clock and a stubbed policy query."""
    store = SimpleNamespace(now=lambda: NOW, auth=None, database=None)
    service = RefundService(store)

    def calculate(
        starts_at, *, snapshot_at=None, price="12.05", policy=None, purchased_at=NOW - 10 * DAY,
    ):
        connection = Mock(spec=Connection)
        connection.execute.return_value.first.return_value = policy
        session = SimpleNamespace(id="unit-session", starts_at=starts_at)
        ticket = SimpleNamespace(
            rule_snapshot={} if snapshot_at is None else {"starts_at": snapshot_at.isoformat()},
            paid_price=Decimal(price),
            created_at=purchased_at,
        )
        return service.quote_locked(connection, session, ticket)

    return calculate


@pytest.mark.parametrize(
    ("remaining", "ratio", "amount"),
    [
        pytest.param(7 * DAY + TICK, "100", "12.05", id="before-7d"),
        pytest.param(7 * DAY, "90", "10.84", id="at-7d"),
        pytest.param(7 * DAY - TICK, "90", "10.84", id="after-7d"),
        pytest.param(3 * DAY + TICK, "90", "10.84", id="before-3d"),
        pytest.param(3 * DAY, "70", "8.43", id="at-3d"),
        pytest.param(3 * DAY - TICK, "70", "8.43", id="after-3d"),
        pytest.param(DAY + TICK, "70", "8.43", id="before-24h"),
    ],
)
def test_refund_fee_at_eligible_cutoffs(quote, remaining, ratio, amount):
    start = NOW + remaining
    assert quote(start, snapshot_at=start) == (Decimal(ratio), Decimal(amount))


@pytest.mark.parametrize("remaining", [DAY, DAY - TICK], ids=["at-24h", "after-24h"])
def test_refund_is_closed_at_and_after_24_hours(quote, remaining):
    start = NOW + remaining
    with pytest.raises(StateConflict, match="24小时"):
        quote(start, snapshot_at=start)


@pytest.mark.parametrize(
    ("price", "expected"),
    [
        pytest.param("0.05", "0.04", id="half-cent-fee-rounds-up"),
        pytest.param("0.03", "0.03", id="sub-half-cent-fee-rounds-down"),
    ],
)
def test_round_fee_before_subtracting_it(quote, price, expected):
    assert quote(NOW + 5 * DAY, price=price) == (Decimal("90"), Decimal(expected))


def test_ordinary_fee_uses_start_time_in_ticket_snapshot(quote):
    assert quote(NOW + 8 * DAY, snapshot_at=NOW + 2 * DAY) == (Decimal("70"), Decimal("8.43"))


def test_missing_snapshot_uses_current_start_time(quote):
    assert quote(NOW + 4 * DAY) == (Decimal("90"), Decimal("10.84"))


def test_policy_without_postponement_uses_the_ordinary_fee(quote):
    policy = SimpleNamespace(postponed_at=None)
    assert quote(NOW + 2 * DAY, policy=policy) == (Decimal("70"), Decimal("8.43"))


@pytest.mark.parametrize(
    "purchased_at", [POSTPONED - TICK, POSTPONED], ids=["before-postponement", "at-postponement"]
)
def test_existing_tickets_qualify_for_full_refund_until_new_start(quote, purchased_at):
    policy = SimpleNamespace(postponed_at=POSTPONED)
    result = quote(NOW + TICK, snapshot_at=NOW - DAY, policy=policy, purchased_at=purchased_at)
    assert result == (Decimal("100"), Decimal("12.05"))


def test_ticket_bought_after_postponement_uses_the_ordinary_fee(quote):
    policy = SimpleNamespace(postponed_at=POSTPONED)
    result = quote(NOW + 2 * DAY, policy=policy, purchased_at=POSTPONED + TICK)
    assert result == (Decimal("70"), Decimal("8.43"))


@pytest.mark.parametrize("starts_at", [NOW, NOW - TICK], ids=["at-new-start", "after-new-start"])
def test_postponement_refund_ends_at_new_start(quote, starts_at):
    policy = SimpleNamespace(postponed_at=POSTPONED)
    with pytest.raises(StateConflict, match="24小时"):
        quote(starts_at, snapshot_at=NOW - DAY, policy=policy)
