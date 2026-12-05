"""Revision 2 adds durable simulated results, anomaly refunds and private key bindings."""

from enum import StrEnum

from sqlalchemy import Boolean, CheckConstraint, Column, ForeignKey, Numeric, String, Text

from ticketing.domain.common import utc_now
from ticketing.domain.orders import PaymentState
from ticketing.infrastructure.tables.base import (
    UTCDateTime,
    enum_column,
    make_table,
    record_columns,
)


class RefundState(StrEnum):
    """Only anomaly refunds are processed in this batch; normal refunds come later."""

    PENDING = "pending"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


SECURITY_BINDINGS = make_table(
    "security_bindings",
    Column("name", String(32), primary_key=True),
    Column("fingerprint", String(64), nullable=False),
    Column("installed_at", UTCDateTime(), nullable=False, default=utc_now),
)

PAYMENT_RESULTS = make_table(
    "payment_results",
    Column("payment_id", String(36), ForeignKey("payments.id"), primary_key=True),
    Column("request_id", String(36), nullable=False, unique=True),
    enum_column("expected_state", PaymentState, "payment_results"),
    Column("recorded_at", UTCDateTime(), nullable=False),
    Column("delivered_at", UTCDateTime()),
    CheckConstraint(
        "expected_state IN ('succeeded','failed','cancelled')", name="ck_results_expected_state"
    ),
)

REFUNDS = make_table(
    "refunds",
    *record_columns(),
    Column("refund_key", String(128), nullable=False, unique=True),
    Column("payment_id", String(36), ForeignKey("payments.id"), nullable=False),
    Column("ticket_id", String(36), ForeignKey("tickets.id")),
    Column("amount", Numeric(18, 6), nullable=False),
    enum_column("state", RefundState, "refunds", default=RefundState.PENDING),
    Column("reason", Text, nullable=False),
    Column("completed_at", UTCDateTime()),
    CheckConstraint("amount >= 0", name="ck_refunds_amount"),
)

NOTIFICATIONS = make_table(
    "notifications",
    *record_columns(),
    Column("recipient_user_id", String(36), ForeignKey("users.id"), nullable=False, index=True),
    Column("object_id", String(36), nullable=False),
    Column("subject", String(191), nullable=False),
    Column("body", Text, nullable=False),
    Column("is_read", Boolean, nullable=False, default=False),
)
