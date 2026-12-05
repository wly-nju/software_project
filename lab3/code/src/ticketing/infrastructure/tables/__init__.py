"""Explicitly load all foundation tables into one metadata registry."""

from ticketing.infrastructure.tables.accounts import IDENTITIES, ROLE_GRANTS, USERS, USER_SPECTATORS
from ticketing.infrastructure.tables.base import METADATA
from ticketing.infrastructure.tables.booking import (
    ACTIVE_CLAIMS,
    AUDIT_LOGS,
    CREDENTIALS,
    ORDERS,
    PAYMENTS,
    TICKETS,
)
from ticketing.infrastructure.tables.catalog import (
    EVENTS,
    SESSION_SEATS,
    SESSION_ZONES,
    SESSIONS,
    TICKET_TYPES,
)
from ticketing.infrastructure.tables.processing import (
    NOTIFICATIONS,
    PAYMENT_RESULTS,
    REFUNDS,
    SECURITY_BINDINGS,
)
from ticketing.infrastructure.tables import workflows  # Register additive workflow tables.
from ticketing.infrastructure.tables.profiles import USER_PROFILES

__all__ = [
    "METADATA",
    "USERS",
    "ROLE_GRANTS",
    "IDENTITIES",
    "USER_SPECTATORS",
    "EVENTS",
    "SESSIONS",
    "SESSION_ZONES",
    "SESSION_SEATS",
    "TICKET_TYPES",
    "ORDERS",
    "TICKETS",
    "ACTIVE_CLAIMS",
    "CREDENTIALS",
    "PAYMENTS",
    "AUDIT_LOGS",
    "NOTIFICATIONS",
    "PAYMENT_RESULTS",
    "REFUNDS",
    "SECURITY_BINDINGS",
    "workflows",
    "USER_PROFILES",
]
