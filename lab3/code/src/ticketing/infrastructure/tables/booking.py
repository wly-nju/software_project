"""Order, payment and active-claim keys enforce the core booking relationships."""

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Column,
    Computed,
    ForeignKey,
    ForeignKeyConstraint,
    JSON,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)

from ticketing.domain.orders import OrderState, PaymentState, TicketState
from ticketing.infrastructure.tables.base import (
    UTCDateTime,
    enum_column,
    make_table,
    record_columns,
)

ORDERS = make_table(
    "orders",
    *record_columns(),
    Column("request_id", String(36), nullable=False, unique=True),
    Column("payload_digest", String(64), nullable=False),
    Column("buyer_user_id", String(36), ForeignKey("users.id"), nullable=False, index=True),
    Column("session_id", String(36), ForeignKey("sessions.id"), nullable=False),
    enum_column("state", OrderState, "orders"),
    Column("total_amount", Numeric(18, 6), nullable=False),
    Column("pay_deadline", UTCDateTime()),
    UniqueConstraint("id", "session_id", name="uq_orders_session"),
    CheckConstraint("total_amount >= 0", name="ck_orders_amount"),
)

TICKETS = make_table(
    "tickets",
    *record_columns(),
    Column("order_id", String(36), nullable=False),
    Column("session_id", String(36), nullable=False),
    Column("ticket_type_id", String(36), nullable=False),
    Column("identity_key", String(64), ForeignKey("identities.identity_key"), nullable=False),
    Column("holder_user_id", String(36), ForeignKey("users.id"), nullable=False),
    Column("seat_id", String(36)),
    Column("paid_price", Numeric(18, 6), nullable=False),
    Column("rule_snapshot", JSON, nullable=False),
    enum_column("state", TicketState, "tickets"),
    Column("transfer_locked", Boolean, nullable=False, default=False),
    ForeignKeyConstraint(["order_id", "session_id"], ["orders.id", "orders.session_id"]),
    ForeignKeyConstraint(
        ["ticket_type_id", "session_id"], ["ticket_types.id", "ticket_types.session_id"]
    ),
    ForeignKeyConstraint(
        ["seat_id", "session_id"], ["session_seats.id", "session_seats.session_id"]
    ),
    UniqueConstraint("id", "session_id", "identity_key", name="uq_tickets_identity"),
    CheckConstraint("paid_price >= 0", name="ck_tickets_price"),
)

ACTIVE_CLAIMS = make_table(
    "active_claims",
    Column("ticket_id", String(36), primary_key=True),
    Column("session_id", String(36), nullable=False),
    Column("identity_key", String(64), nullable=False),
    Column("seat_id", String(36)),
    ForeignKeyConstraint(
        ["ticket_id", "session_id", "identity_key"],
        ["tickets.id", "tickets.session_id", "tickets.identity_key"],
    ),
    ForeignKeyConstraint(
        ["seat_id", "session_id"], ["session_seats.id", "session_seats.session_id"]
    ),
    UniqueConstraint("session_id", "identity_key", name="uq_claims_identity"),
    UniqueConstraint("session_id", "seat_id", name="uq_claims_seat"),
)

CREDENTIALS = make_table(
    "credentials",
    *record_columns(),
    Column("ticket_id", String(36), ForeignKey("tickets.id"), nullable=False),
    Column("token_digest", String(64), nullable=False, unique=True),
    Column("revoked_at", UTCDateTime()),
    Column(
        "active_ticket_id",
        String(36),
        Computed(
            "CASE WHEN revoked_at IS NULL THEN ticket_id ELSE NULL END",
            persisted=True,
        ),
    ),
    UniqueConstraint("active_ticket_id", name="uq_credentials_current"),
)

PAYMENTS = make_table(
    "payments",
    *record_columns(),
    Column("order_id", String(36), ForeignKey("orders.id"), nullable=False, index=True),
    Column("provider_transaction_id", String(128), nullable=False, unique=True),
    Column("original_account", String(191), nullable=False),
    Column("amount", Numeric(18, 6), nullable=False),
    enum_column("state", PaymentState, "payments"),
    Column("paid_at", UTCDateTime()),
    CheckConstraint("amount >= 0", name="ck_payments_amount"),
)

AUDIT_LOGS = make_table(
    "audit_logs",
    *record_columns(),
    Column("actor_user_id", String(36), ForeignKey("users.id")),
    Column("actor_role", String(32), nullable=False),
    Column("action", String(128), nullable=False),
    Column("object_type", String(64), nullable=False),
    Column("object_id", String(36), nullable=False, index=True),
    Column("before_after", JSON, nullable=False),
    Column("result", String(32), nullable=False),
    Column("reason", Text),
)
