"""Business boundaries that must hold before a UI or database is involved."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

import pytest

from ticketing.domain.access import AccountKind, Role, RoleGrant, User
from ticketing.domain.catalog import Event, EventStatus, SalesStatus, Session, TicketType
from ticketing.domain.common import DomainError, StateConflict, require_amount
from ticketing.domain.orders import Order, Ticket, TicketAction, TicketState


@pytest.fixture(name="ticket")
def ticket_fixture() -> Ticket:
    """Synthetic ticket with no real identity or payment information."""
    return Ticket(
        uuid4(),
        uuid4(),
        uuid4(),
        uuid4(),
        "a" * 64,
        uuid4(),
        Decimal("10.00"),
        TicketState.REGISTERED,
    )


def test_scope_does_not_leak_to_other_event_or_session() -> None:
    """An organizer grant never grants check-in rights or another event."""
    user_id, event_id, session_id = uuid4(), uuid4(), uuid4()
    user = User(user_id, "organizer", grants=(RoleGrant(user_id, Role.ORGANIZER, event_id),))
    assert user.can_access(Role.PARTICIPANT)
    assert user.can_access(Role.ORGANIZER, event_id=event_id)
    assert not user.can_access(Role.ORGANIZER, event_id=uuid4())
    assert not user.can_access(Role.ORGANIZER)
    assert not user.can_access(Role.CHECKER, session_id=session_id)
    assert not user.can_access(Role.ADMINISTRATOR)


def test_admin_cannot_mix_with_ordinary_roles() -> None:
    """An administrator acts through explicit administrative operations."""
    user_id = uuid4()
    admin = User(user_id, "admin", AccountKind.ADMINISTRATOR)
    assert admin.can_access(Role.ADMINISTRATOR)
    assert not admin.can_access(Role.PARTICIPANT)
    with pytest.raises(DomainError):
        replace(admin, grants=(RoleGrant(user_id, Role.CHECKER, session_id=uuid4()),))


def test_grant_rejects_wrong_scope_and_wrong_owner() -> None:
    """Invalid grants fail at construction rather than becoming global roles."""
    with pytest.raises(DomainError):
        RoleGrant(uuid4(), Role.CHECKER, event_id=uuid4())
    with pytest.raises(DomainError):
        User(uuid4(), "owner", grants=(RoleGrant(uuid4(), Role.ORGANIZER, uuid4()),))


def test_booking_opening_included_and_closing_excluded() -> None:
    """REQ-015 explicitly defines these two boundaries."""
    opening = datetime(2026, 12, 5, tzinfo=timezone.utc)
    session = Session(
        uuid4(),
        uuid4(),
        opening + timedelta(days=2),
        opening + timedelta(days=2, hours=2),
        opening,
        opening + timedelta(days=1),
        2,
        SalesStatus.OPEN,
    )
    session.assert_sale_allowed(opening)
    with pytest.raises(StateConflict):
        session.assert_sale_allowed(session.sales_closes_at)
    with pytest.raises(StateConflict):
        replace(session, sales_status=SalesStatus.PAUSED).assert_sale_allowed(opening)
    with pytest.raises(DomainError):
        session.assert_sale_allowed(opening.replace(tzinfo=None))


def test_review_resubmission_and_capacity_floor() -> None:
    """Publication cannot be bypassed and capacity cannot undercut occupancy."""
    event = Event(uuid4(), uuid4(), "测试活动", "演出", EventStatus.REJECTED)
    assert event.submit_review().status == EventStatus.REVIEWING
    with pytest.raises(StateConflict):
        replace(event, status=EventStatus.PUBLISHED).submit_review()
    ticket_type = TicketType(uuid4(), uuid4(), "普通票", 90, Decimal("10"))
    ticket_type.validate_capacity(80)
    with pytest.raises(DomainError):
        ticket_type.validate_capacity(100)


@pytest.mark.parametrize(
    "amount", [0.1, Decimal("NaN"), Decimal("Infinity"), Decimal("-1"), Decimal("0.0000001")]
)
def test_invalid_money_is_not_silently_rounded(amount) -> None:
    """Storage cannot introduce floats, non-finite values or hidden rounding."""
    with pytest.raises(DomainError):
        require_amount(amount)


@pytest.mark.parametrize("count", [0, 5])
def test_order_size_is_one_to_four(ticket: Ticket, count: int) -> None:
    """An empty or over-limit submission cannot become an order."""
    items = tuple(replace(ticket, id=uuid4(), identity_key=str(index)) for index in range(count))
    with pytest.raises(DomainError, match="1～4"):
        Order(ticket.order_id, uuid4(), uuid4(), ticket.session_id, "b" * 64, items)


def test_order_rejects_cross_session_and_duplicate_identity(ticket: Ticket) -> None:
    """Atomic submission validates the entire set, including purchases for others."""
    with pytest.raises(DomainError, match="同一主订单和场次"):
        Order(ticket.order_id, uuid4(), uuid4(), uuid4(), "b" * 64, (ticket,))
    with pytest.raises(DomainError, match="重复占位"):
        Order(
            ticket.order_id,
            uuid4(),
            uuid4(),
            ticket.session_id,
            "b" * 64,
            (ticket, replace(ticket, id=uuid4())),
        )
    other = replace(ticket, id=uuid4(), identity_key="c" * 64)
    order = Order(ticket.order_id, uuid4(), uuid4(), ticket.session_id, "b" * 64, (ticket, other))
    assert order.total_amount == Decimal("20.00")


@pytest.mark.parametrize(
    "state",
    [
        TicketState.CANCELLED,
        TicketState.REFUNDED,
        TicketState.INVALIDATED,
        TicketState.PENDING_PAYMENT,
    ],
)
def test_non_admissible_ticket_cannot_check_in(ticket: Ticket, state: TicketState) -> None:
    """Terminal and unpaid tickets cannot be revived through check-in."""
    with pytest.raises(StateConflict):
        replace(ticket, state=state).transition(TicketAction.CHECK_IN, expected=state)


def test_stale_state_and_transfer_lock_block_mutation(ticket: Ticket) -> None:
    """An old page and a transfer lock must both stop a command."""
    with pytest.raises(StateConflict):
        ticket.transition(TicketAction.CHECK_IN, expected=TicketState.PENDING_PAYMENT)
    with pytest.raises(StateConflict):
        replace(ticket, transfer_locked=True).transition(
            TicketAction.CHECK_IN, expected=TicketState.REGISTERED
        )
    assert ticket.state == TicketState.REGISTERED


def test_cancelled_session_cannot_be_restored_by_refund_failure(ticket: Ticket) -> None:
    """A cancellation wins over a delayed failure; history remains separate."""
    refunding = replace(ticket, state=TicketState.REFUNDING)
    with pytest.raises(StateConflict):
        refunding.transition(
            TicketAction.REFUND_FAILED, expected=TicketState.REFUNDING, session_cancelled=True
        )
    invalid = replace(ticket, transfer_locked=True).transition(
        TicketAction.CANCEL_SESSION, expected=ticket.state, session_cancelled=True
    )
    assert invalid.state == TicketState.INVALIDATED and not invalid.transfer_locked
    pending = replace(ticket, state=TicketState.PENDING_PAYMENT).transition(
        TicketAction.CANCEL_SESSION, expected=TicketState.PENDING_PAYMENT, session_cancelled=True
    )
    assert pending.state == TicketState.CANCELLED


def test_correction_requires_approval_and_advances_version(ticket: Ticket) -> None:
    """Approved correction is explicit; the original immutable object is unchanged."""
    checked = replace(ticket, state=TicketState.CHECKED_IN)
    with pytest.raises(StateConflict):
        checked.transition(TicketAction.APPROVED_CORRECTION, expected=checked.state)
    corrected = checked.transition(
        TicketAction.APPROVED_CORRECTION, expected=checked.state, correction_approved=True
    )
    assert corrected.state == TicketState.REGISTERED
    assert corrected.version == checked.version + 1
    assert checked.state == TicketState.CHECKED_IN
