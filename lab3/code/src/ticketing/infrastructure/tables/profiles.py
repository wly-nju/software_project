"""A verified simulation identity belongs to an account, apart from proxy spectators."""

from sqlalchemy import Column, ForeignKey, String

from ticketing.infrastructure.tables.base import UTCDateTime, make_table

USER_PROFILES = make_table(
    "user_profiles",
    Column("user_id", String(36), ForeignKey("users.id"), primary_key=True),
    Column("identity_key", String(64), ForeignKey("identities.identity_key"), nullable=False),
    Column("verified_at", UTCDateTime(), nullable=False),
    Column("nickname", String(128), nullable=False, default=""),
)
