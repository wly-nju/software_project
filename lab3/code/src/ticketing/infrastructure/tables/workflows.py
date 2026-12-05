"""Additive workflow tables; existing paid tickets and historical schema stay intact."""

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    Computed,
    ForeignKey,
    Integer,
    JSON,
    LargeBinary,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)

from ticketing.domain.common import utc_now
from ticketing.infrastructure.tables.base import UTCDateTime, make_table, record_columns

WAIT_ENTRIES = make_table(
    "wait_entries",
    Column("sequence", BigInteger, primary_key=True, autoincrement=True),
    Column("id", String(36), nullable=False, unique=True),
    Column("created_at", UTCDateTime(), nullable=False, default=utc_now),
    Column("user_id", String(36), ForeignKey("users.id"), nullable=False),
    Column("identity_key", String(64), ForeignKey("identities.identity_key"), nullable=False),
    Column("session_id", String(36), ForeignKey("sessions.id"), nullable=False, index=True),
    Column("ticket_type_id", String(36), ForeignKey("ticket_types.id"), nullable=False),
    Column("state", String(32), nullable=False, default="waiting"),
    Column("ticket_id", String(36), ForeignKey("tickets.id")),
    Column(
        "active_key",
        String(160),
        Computed(
            "CASE WHEN state = 'waiting' THEN CONCAT(identity_key, ':', session_id, ':', "
            "ticket_type_id) ELSE NULL END",
            persisted=True,
        ),
    ),
    UniqueConstraint("active_key", name="uq_wait_active"),
    CheckConstraint(
        "state IN ('waiting','promoted','withdrawn','expired','superseded')", name="ck_wait_state"
    ),
)

EVENT_DETAILS = make_table(
    "event_details",
    Column("event_id", String(36), ForeignKey("events.id"), primary_key=True),
    Column("content", JSON, nullable=False),
)
EVENT_MEDIA = make_table(
    "event_media",
    *record_columns(),
    Column("event_id", String(36), ForeignKey("events.id"), nullable=False),
    Column("label", String(128), nullable=False),
    Column("mime_type", String(64), nullable=False),
    Column("content", LargeBinary(length=16_000_000), nullable=False),
)
SESSION_POLICIES = make_table(
    "session_policies",
    Column("session_id", String(36), ForeignKey("sessions.id"), primary_key=True),
    Column("venue_capacity", Integer, nullable=False),
    Column("postponed_at", UTCDateTime()),
    Column("previous_starts_at", UTCDateTime()),
    CheckConstraint("venue_capacity >= 0", name="ck_policy_venue_capacity"),
)
CHANGE_REQUESTS = make_table(
    "change_requests",
    *record_columns(),
    Column("event_id", String(36), ForeignKey("events.id"), nullable=False, index=True),
    Column("applicant_id", String(36), ForeignKey("users.id"), nullable=False),
    Column("state", String(32), nullable=False, default="pending"),
    Column("payload", JSON, nullable=False),
    Column("previous_sales", JSON, nullable=False),
    Column("reason", Text, nullable=False),
    Column("review_reason", Text),
    Column("reviewer_id", String(36), ForeignKey("users.id")),
    Column(
        "active_event",
        String(36),
        Computed(
            "CASE WHEN state IN ('pending','rejected') THEN event_id ELSE NULL END", persisted=True
        ),
    ),
    UniqueConstraint("active_event", name="uq_change_active"),
)
CANCELLATION_REQUESTS = make_table(
    "cancellation_requests",
    *record_columns(),
    Column("event_id", String(36), ForeignKey("events.id"), nullable=False),
    Column("session_id", String(36), ForeignKey("sessions.id")),
    Column("applicant_id", String(36), ForeignKey("users.id"), nullable=False),
    Column("cause", String(32), nullable=False),
    Column("reason", Text, nullable=False),
    Column("state", String(32), nullable=False, default="pending"),
    Column("review_reason", Text),
)
REFUND_BATCHES = make_table(
    "refund_batches",
    *record_columns(),
    Column("session_id", String(36), ForeignKey("sessions.id"), nullable=False, unique=True),
    Column("cancelled_at", UTCDateTime(), nullable=False),
    Column("cause", String(32), nullable=False),
    Column("reason", Text, nullable=False),
    Column("checked_ratio", Numeric(5, 2), nullable=False, default="100"),
    Column("frozen_at", UTCDateTime()),
    Column("adjustment_reason", Text),
    CheckConstraint("checked_ratio >= 0 AND checked_ratio <= 100", name="ck_batch_ratio"),
)
CANCELLED_TICKETS = make_table(
    "cancelled_tickets",
    Column("ticket_id", String(36), ForeignKey("tickets.id"), primary_key=True),
    Column("batch_id", String(36), ForeignKey("refund_batches.id"), nullable=False),
    Column("previous_state", String(32), nullable=False),
)
REFUND_CASES = make_table(
    "refund_cases",
    Column("refund_id", String(36), ForeignKey("refunds.id"), primary_key=True),
    Column("kind", String(32), nullable=False),
    Column("batch_id", String(36), ForeignKey("refund_batches.id")),
    Column("ratio", Numeric(5, 2), nullable=False),
    Column("superseded", Boolean, nullable=False, default=False),
)
REFUND_RESULTS = make_table(
    "refund_results",
    Column("refund_id", String(36), ForeignKey("refunds.id"), primary_key=True),
    Column("success", Boolean, nullable=False),
    Column("recorded_at", UTCDateTime(), nullable=False),
    Column("delivered_at", UTCDateTime()),
)
TRANSFERS = make_table(
    "transfers",
    *record_columns(),
    Column("ticket_id", String(36), ForeignKey("tickets.id"), nullable=False, index=True),
    Column("sender_id", String(36), ForeignKey("users.id"), nullable=False),
    Column("recipient_id", String(36), ForeignKey("users.id"), nullable=False),
    Column("recipient_identity", String(64), ForeignKey("identities.identity_key"), nullable=False),
    Column("sender_identity", String(64), ForeignKey("identities.identity_key"), nullable=False),
    Column("state", String(32), nullable=False, default="pending"),
    Column("is_return", Boolean, nullable=False, default=False),
    Column("expires_at", UTCDateTime(), nullable=False),
    Column(
        "active_ticket",
        String(36),
        Computed("CASE WHEN state = 'pending' THEN ticket_id ELSE NULL END", persisted=True),
    ),
    UniqueConstraint("active_ticket", name="uq_transfer_pending"),
)
TICKET_ORIGINS = make_table(
    "ticket_origins",
    Column("ticket_id", String(36), ForeignKey("tickets.id"), primary_key=True),
    Column("identity_key", String(64), ForeignKey("identities.identity_key"), nullable=False),
    Column("holder_id", String(36), ForeignKey("users.id"), nullable=False),
    Column("outward_used", Boolean, nullable=False, default=False),
)
CHECKINS = make_table(
    "checkins",
    *record_columns(),
    Column("ticket_id", String(36), ForeignKey("tickets.id"), nullable=False, index=True),
    Column("checker_id", String(36), ForeignKey("users.id"), nullable=False),
    Column("occurred_at", UTCDateTime(), nullable=False),
    Column("credential_digest", String(64), nullable=False),
    Column("origin", String(16), nullable=False),
    Column("effective", Boolean, nullable=False, default=True),
    Column(
        "active_ticket",
        String(36),
        Computed("CASE WHEN effective = 1 THEN ticket_id ELSE NULL END", persisted=True),
    ),
    UniqueConstraint("active_ticket", name="uq_checkins_effective"),
)
ABSENCES = make_table(
    "absences",
    *record_columns(),
    Column("ticket_id", String(36), ForeignKey("tickets.id"), nullable=False),
    Column("marked_at", UTCDateTime(), nullable=False),
    Column("actor_id", String(36), ForeignKey("users.id")),
)
CORRECTIONS = make_table(
    "corrections",
    *record_columns(),
    Column("ticket_id", String(36), ForeignKey("tickets.id"), nullable=False),
    Column("applicant_id", String(36), ForeignKey("users.id"), nullable=False),
    Column("from_state", String(32), nullable=False),
    Column("state", String(32), nullable=False, default="pending"),
    Column("reason", Text, nullable=False),
    Column("review_reason", Text),
    Column("reviewer_id", String(36), ForeignKey("users.id")),
)
OFFLINE_BUNDLES = make_table(
    "offline_bundles",
    *record_columns(),
    Column("checker_id", String(36), ForeignKey("users.id"), nullable=False),
    Column("session_id", String(36), ForeignKey("sessions.id"), nullable=False),
    Column("expires_at", UTCDateTime(), nullable=False),
    Column("payload_digest", String(64), nullable=False),
)
OFFLINE_EVENTS = make_table(
    "offline_events",
    *record_columns(),
    Column("device_event_id", String(36), nullable=False, unique=True),
    Column("bundle_id", String(36), ForeignKey("offline_bundles.id"), nullable=False),
    Column("ticket_id", String(36), ForeignKey("tickets.id")),
    Column("credential_digest", String(64), nullable=False),
    Column("occurred_at", UTCDateTime(), nullable=False),
    Column("state", String(32), nullable=False),
    Column("reason", Text, nullable=False),
    Column("review_reason", Text),
    Column("reviewer_id", String(36), ForeignKey("users.id")),
)
REMINDERS = make_table(
    "reminder_subscriptions",
    *record_columns(),
    Column("user_id", String(36), ForeignKey("users.id"), nullable=False),
    Column("event_id", String(36), ForeignKey("events.id"), nullable=False),
    Column("active", Boolean, nullable=False, default=True),
    Column("notified_at", UTCDateTime()),
    UniqueConstraint("user_id", "event_id", name="uq_reminder_user_event"),
)
NOTIFICATION_DELIVERIES = make_table(
    "notification_deliveries",
    Column("notification_id", String(36), ForeignKey("notifications.id"), primary_key=True),
    Column("state", String(32), nullable=False, default="pending"),
    Column("attempts", Integer, nullable=False, default=0),
    Column("next_attempt_at", UTCDateTime(), nullable=False, default=utc_now),
    Column("simulated_failure", Boolean, nullable=False, default=False),
)
