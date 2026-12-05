"""Basic activity entities and validation from REQ-004/005/007/015."""

from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from uuid import UUID

from ticketing.domain.common import (
    DomainError,
    StateConflict,
    require_amount,
    require_aware,
    require_capacity,
)


class EventStatus(StrEnum):
    """Initial review stages; published-change workflows are a later use case."""

    DRAFT = "draft"
    REVIEWING = "reviewing"
    REJECTED = "rejected"
    APPROVED = "approved"
    PUBLISHED = "published"
    WITHDRAWN = "withdrawn"


class SalesStatus(StrEnum):
    """Inventory alone cannot override a sales suspension or cancellation."""

    SCHEDULED = "scheduled"
    OPEN = "open"
    PAUSED = "paused"
    CANCELLED = "cancelled"
    ENDED = "ended"


@dataclass(frozen=True)
class Event:
    """An organizer-owned activity; full review still needs service-level checks."""

    id: UUID
    owner_user_id: UUID
    name: str
    category: str
    status: EventStatus = EventStatus.DRAFT

    def __post_init__(self) -> None:
        """Post init."""
        if not self.name.strip() or not self.category.strip():
            raise DomainError("活动名称和分类不能为空。")

    def submit_review(self) -> "Event":
        """Resubmission is allowed after rejection, not after publication."""
        if self.status not in {EventStatus.DRAFT, EventStatus.REJECTED}:
            raise StateConflict("当前活动状态不能提交初始审核。")
        return replace(self, status=EventStatus.REVIEWING)


@dataclass(frozen=True)
# UML value records intentionally keep the session's eight related fields together.
class Session:  # pylint: disable=too-many-instance-attributes
    """A single session with explicit UTC-comparable booking boundaries."""

    id: UUID
    event_id: UUID
    starts_at: datetime
    ends_at: datetime
    sales_opens_at: datetime
    sales_closes_at: datetime
    capacity: int
    sales_status: SalesStatus = SalesStatus.SCHEDULED

    def __post_init__(self) -> None:
        """Post init."""
        for value in (self.starts_at, self.ends_at, self.sales_opens_at, self.sales_closes_at):
            require_aware(value)
        if self.starts_at >= self.ends_at or self.sales_opens_at >= self.sales_closes_at:
            raise DomainError("开始时间必须早于结束时间。")
        require_capacity(self.capacity)

    def assert_sale_allowed(self, now: datetime) -> None:
        """Use [opening, closing); event publication must also be checked by a service."""
        require_aware(now)
        if self.sales_status != SalesStatus.OPEN:
            raise StateConflict("当前场次不允许新报名。")
        if not self.sales_opens_at <= now < self.sales_closes_at:
            raise StateConflict("当前不在报名时段内。")


@dataclass(frozen=True)
class TicketType:
    """Capacity counts active claims, including pending payment and refunding."""

    id: UUID
    session_id: UUID
    name: str
    capacity: int
    price: Decimal
    enabled: bool = True

    def __post_init__(self) -> None:
        """Post init."""
        require_capacity(self.capacity)
        require_amount(self.price)
        if not self.name.strip():
            raise DomainError("票种名称不能为空。")

    def validate_capacity(self, occupied: int) -> None:
        """Refuse reductions below committed occupancy."""
        require_capacity(occupied)
        if self.capacity < occupied:
            raise DomainError("票种容量不能低于当前占用数量。")


@dataclass(frozen=True)
class SessionSeat:
    """Seat IDs belong to a session and region, not to a historical order."""

    id: UUID
    session_id: UUID
    zone_id: UUID
    label: str
