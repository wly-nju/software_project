"""Order aggregates and guarded ticket state changes from REQ-010/031/039."""

from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from uuid import UUID

from ticketing.domain.common import DomainError, StateConflict, require_amount, require_aware


class TicketState(StrEnum):
    """Transfer locks and refund progress are not extra ticket states."""

    PENDING_PAYMENT = "pending_payment"
    REGISTERED = "registered"
    REFUNDING = "refunding"
    REFUNDED = "refunded"
    CANCELLED = "cancelled"
    INVALIDATED = "invalidated"
    CHECKED_IN = "checked_in"
    ABSENT = "absent"


class OrderState(StrEnum):
    """Aggregate processing status; the individual ticket remains authoritative."""

    PENDING_PAYMENT = "pending_payment"
    CONFIRMED = "confirmed"
    CLOSED = "closed"


class PaymentState(StrEnum):
    """Historical payment outcomes do not automatically revive a closed order."""

    PENDING = "pending"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    LATE_SUCCESS = "late_success"


class TicketAction(StrEnum):
    """Separate causes prevent a correction from looking like an ordinary rollback."""

    PAYMENT_SUCCEEDED = "payment_succeeded"
    PAYMENT_EXPIRED = "payment_expired"
    REQUEST_REFUND = "request_refund"
    REFUND_SUCCEEDED = "refund_succeeded"
    REFUND_FAILED = "refund_failed"
    FREE_CANCEL = "free_cancel"
    CHECK_IN = "check_in"
    MARK_ABSENT = "mark_absent"
    OFFLINE_CHECK_IN = "offline_check_in"
    APPROVED_CORRECTION = "approved_correction"
    CANCEL_SESSION = "cancel_session"


_TRANSITIONS = {
    TicketAction.PAYMENT_SUCCEEDED: ({TicketState.PENDING_PAYMENT}, TicketState.REGISTERED),
    TicketAction.PAYMENT_EXPIRED: ({TicketState.PENDING_PAYMENT}, TicketState.CANCELLED),
    TicketAction.REQUEST_REFUND: ({TicketState.REGISTERED}, TicketState.REFUNDING),
    TicketAction.REFUND_SUCCEEDED: ({TicketState.REFUNDING}, TicketState.REFUNDED),
    TicketAction.REFUND_FAILED: ({TicketState.REFUNDING}, TicketState.REGISTERED),
    TicketAction.FREE_CANCEL: ({TicketState.REGISTERED}, TicketState.CANCELLED),
    TicketAction.CHECK_IN: ({TicketState.REGISTERED}, TicketState.CHECKED_IN),
    TicketAction.MARK_ABSENT: ({TicketState.REGISTERED}, TicketState.ABSENT),
    TicketAction.OFFLINE_CHECK_IN: ({TicketState.ABSENT}, TicketState.CHECKED_IN),
    TicketAction.APPROVED_CORRECTION: (
        {TicketState.CHECKED_IN, TicketState.ABSENT},
        TicketState.REGISTERED,
    ),
}


@dataclass(frozen=True)
# This immutable UML entity has more fields than a behavior-only class.
class Ticket:  # pylint: disable=too-many-instance-attributes
    """A snapshot-backed ticket; use services for authority, timing and atomic writes."""

    id: UUID
    order_id: UUID
    session_id: UUID
    ticket_type_id: UUID
    identity_key: str
    holder_user_id: UUID
    paid_price: Decimal
    state: TicketState
    seat_id: UUID | None = None
    transfer_locked: bool = False
    version: int = 1

    def __post_init__(self) -> None:
        """Post init."""
        require_amount(self.paid_price)

    def transition(
        self,
        action: TicketAction,
        *,
        expected: TicketState,
        session_cancelled: bool = False,
        correction_approved: bool = False,
    ) -> "Ticket":
        """Validate a state edge; callers still coordinate claims, audit and history."""
        if self.state != expected:
            raise StateConflict("票据状态已变化，请刷新后重试。")
        if action == TicketAction.CANCEL_SESSION:
            return self._cancel_session(session_cancelled)
        if session_cancelled:
            raise StateConflict("场次已取消，禁止恢复票据或入场资格。")
        if self.transfer_locked:
            raise StateConflict("票据转赠待接收期间已锁定。")
        sources, target = _TRANSITIONS[action]
        if self.state not in sources:
            raise StateConflict("禁止当前票据状态转换。")
        if action == TicketAction.APPROVED_CORRECTION and not correction_approved:
            raise StateConflict("恢复已检票或缺席票据需要管理员批准。")
        if action == TicketAction.FREE_CANCEL and self.paid_price != 0:
            raise DomainError("收费票不能通过免费取消流程处理。")
        if action == TicketAction.REQUEST_REFUND and self.paid_price == 0:
            raise DomainError("免费票不产生退款。")
        return replace(self, state=target, version=self.version + 1)

    def _cancel_session(self, cancelled: bool) -> "Ticket":
        """Cancel session."""
        if not cancelled:
            raise StateConflict("场次取消转换必须以已取消场次为依据。")
        if self.state in {TicketState.CANCELLED, TicketState.REFUNDED, TicketState.INVALIDATED}:
            raise StateConflict("终态票据不重复转换或释放占位。")
        target = (
            TicketState.CANCELLED
            if self.state == TicketState.PENDING_PAYMENT
            else TicketState.INVALIDATED
        )
        return replace(self, state=target, transfer_locked=False, version=self.version + 1)


@dataclass(frozen=True)
class Order:
    """One atomic submission contains 1–4 tickets for exactly one session."""

    id: UUID
    request_id: UUID
    buyer_user_id: UUID
    session_id: UUID
    payload_digest: str
    tickets: tuple[Ticket, ...]
    pay_deadline: datetime | None = None

    def __post_init__(self) -> None:
        """Post init."""
        if not 1 <= len(self.tickets) <= 4:
            raise DomainError("一次下单必须包含1～4张子票。")
        if any(
            item.order_id != self.id or item.session_id != self.session_id for item in self.tickets
        ):
            raise DomainError("子票必须属于同一主订单和场次。")
        if len({item.identity_key for item in self.tickets}) != len(self.tickets):
            raise DomainError("同一观演人在一个场次不能重复占位。")
        seats = [item.seat_id for item in self.tickets if item.seat_id is not None]
        if len(set(seats)) != len(seats):
            raise DomainError("同一座位不能在订单内重复选择。")
        if self.pay_deadline is not None:
            require_aware(self.pay_deadline)

    @property
    def total_amount(self) -> Decimal:
        """Compute from snapshots without binary floating point."""
        return sum((item.paid_price for item in self.tickets), Decimal("0"))


@dataclass(frozen=True)
class Payment:
    """A payment belongs to one order; multiple historical attempts may exist."""

    id: UUID
    order_id: UUID
    provider_transaction_id: str
    original_account: str
    amount: Decimal
    state: PaymentState = PaymentState.PENDING

    def __post_init__(self) -> None:
        """Post init."""
        require_amount(self.amount)
        if not self.provider_transaction_id.strip() or not self.original_account.strip():
            raise DomainError("支付流水号和原支付账户不能为空。")
