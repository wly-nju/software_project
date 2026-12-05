"""Shared domain validation, independent of database and UI libraries."""

from datetime import datetime, timezone
from decimal import Decimal


class DomainError(ValueError):
    """An input or command violates a business invariant."""


class StateConflict(DomainError):
    """A command was issued against a stale or forbidden state."""


def utc_now() -> datetime:
    """Return an aware timestamp; persistence converts it to UTC explicitly."""
    return datetime.now(timezone.utc)


def require_aware(value: datetime) -> None:
    """Reject ambiguous local timestamps before comparing or storing them."""
    if value.tzinfo is None or value.utcoffset() is None:
        raise DomainError("时间必须带有时区。")


def require_amount(value: Decimal) -> None:
    """Reject floats, non-finite values and implicit storage rounding.

    DECIMAL(18,6) is a provisional storage format, not a refund rounding policy.
    Values that do not fit must be rejected rather than rounded silently.
    """
    if not isinstance(value, Decimal) or not value.is_finite() or value < 0:
        raise DomainError("金额必须为非负、有限的Decimal值，禁止使用浮点数。")
    if value >= Decimal("1000000000000") or value != value.quantize(Decimal("0.000001")):
        raise DomainError("金额超出当前存储格式，拒绝自动舍入。")


def require_capacity(value: int) -> None:
    """Zero capacity is valid, but booleans and negative capacity are not."""
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise DomainError("容量必须为非负整数。")
