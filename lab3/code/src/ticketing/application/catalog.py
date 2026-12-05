"""Creation authorization, draft configuration, review and controlled publication."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from uuid import UUID, uuid4

from sqlalchemy import or_, select

from ticketing.application.auth import AuthService
from ticketing.application.context import AccessDenied, ApplicationError, parse_uuid, write_audit
from ticketing.application.workflow import cents
from ticketing.domain.access import AccountKind, Role
from ticketing.domain.catalog import Event, EventStatus, Session, TicketType
from ticketing.domain.common import StateConflict, require_aware, require_capacity, utc_now
from ticketing.infrastructure.tables import (
    AUDIT_LOGS,
    EVENTS,
    ROLE_GRANTS,
    SESSION_SEATS,
    SESSION_ZONES,
    SESSIONS,
    TICKET_TYPES,
    USERS,
)
from ticketing.infrastructure.tables.workflows import EVENT_DETAILS, EVENT_MEDIA, SESSION_POLICIES


@dataclass(frozen=True)
class EventRef:
    """Every modification carries the version the user actually reviewed."""

    id: str
    version: int


@dataclass(frozen=True)
class EventDraft:
    """The basic public activity fields supported in this batch."""

    name: str
    category: str
    description: str = ""


@dataclass(frozen=True)
# Transport fields mirror the domain session, without duplicating validation logic.
# pylint: disable=duplicate-code
class SessionDraft:  # pylint: disable=too-many-instance-attributes
    """A complete session input, with aware times and independent sales controls."""

    city: str
    venue: str
    starts_at: datetime
    ends_at: datetime
    sales_opens_at: datetime
    sales_closes_at: datetime
    capacity: int
    waitlist_enabled: bool = False
    transfer_enabled: bool = False


# pylint: enable=duplicate-code


@dataclass(frozen=True)
class TicketTypeDraft:
    """Rules are stored for future snapshots, not used to invent refund policy."""

    name: str
    capacity: int
    price: Decimal
    rules: dict
    zone_id: str | None = None


@dataclass(frozen=True)
class ScopedGrant:
    """Administrative role changes name one ordinary account and one scope."""

    user_id: str
    role: Role
    scope_id: str


class CatalogService:
    """All protected operations recheck actor, scope, state and aggregate version."""

    def __init__(self, auth: AuthService) -> None:
        """Init."""
        self.auth = auth
        self.database = auth.database

    def request_creation(self, token: str, draft: EventDraft) -> str:
        """An ordinary user requests a shell, without obtaining an organizer grant."""
        event_id = str(uuid4())
        with self.database.transaction() as connection:
            actor = self.auth.actor(connection, token, lock=True)
            if actor.account_kind != AccountKind.ORDINARY:
                raise AccessDenied("创建申请由普通账号提交，管理员负责审批。")
            Event(UUID(event_id), actor.id, draft.name, draft.category)
            connection.execute(
                EVENTS.insert().values(
                    id=event_id,
                    owner_user_id=str(actor.id),
                    name=draft.name.strip(),
                    category=draft.category.strip(),
                    description=draft.description,
                    status=EventStatus.DRAFT,
                )
            )
            write_audit(
                connection,
                actor,
                "event.creation_requested",
                event_id,
                details={"name": draft.name, "status": "pending_authorization"},
            )
        return event_id

    @staticmethod
    def locked_event(connection, ref: EventRef):
        """Locked event."""
        event = connection.execute(
            select(EVENTS).where(EVENTS.c.id == parse_uuid(ref.id)).with_for_update()
        ).first()
        if event is None:
            raise ApplicationError("活动不存在。")
        if event.version != ref.version:
            raise StateConflict("活动已被修改，请刷新后重试。")
        return event

    @staticmethod
    def can_manage(actor, event_id: str) -> bool:
        """Can manage."""
        return actor.can_access(Role.ADMINISTRATOR) or actor.can_access(
            Role.ORGANIZER, event_id=UUID(event_id)
        )

    def editable_event(self, connection, token: str, ref: EventRef):
        """Editable event."""
        actor = self.auth.actor(connection, token, lock=True)
        event = self.locked_event(connection, ref)
        if not self.can_manage(actor, event.id):
            raise AccessDenied("尚未获得该活动的组织者权限，或授权已撤销。")
        if event.status not in {EventStatus.DRAFT, EventStatus.REJECTED}:
            raise StateConflict("当前阶段禁止修改核心配置，请先完成审核或使用后续变更流程。")
        return actor, event

    @staticmethod
    def change_event(connection, event, **values) -> None:
        """Change event."""
        connection.execute(
            EVENTS.update()
            .where(EVENTS.c.id == event.id)
            .values(**values, version=event.version + 1)
        )

    def decide_creation(self, token: str, ref: EventRef, approve: bool, reason: str = "") -> None:
        """User-confirmed flow: approve first, then grant this activity's organizer role."""
        with self.database.transaction() as connection:
            actor = self.auth.require_admin(connection, token)
            event = self.locked_event(connection, ref)
            if event.status != EventStatus.DRAFT:
                raise StateConflict("该活动已进入后续阶段，不能重复审批创建申请。")
            existing = connection.execute(
                select(ROLE_GRANTS.c.id).where(
                    ROLE_GRANTS.c.user_id == event.owner_user_id, ROLE_GRANTS.c.event_id == event.id
                )
            ).first()
            if existing:
                raise StateConflict("创建申请已批准，不重复授权。")
            if not approve and not reason.strip():
                raise ApplicationError("驳回创建申请必须填写原因。")
            if approve:
                connection.execute(
                    ROLE_GRANTS.insert().values(
                        user_id=event.owner_user_id, role=Role.ORGANIZER, event_id=event.id
                    )
                )
            self.change_event(connection, event)
            write_audit(
                connection,
                actor,
                "event.creation_approved" if approve else "event.creation_rejected",
                event.id,
                details={"organizer_user_id": event.owner_user_id},
                reason=reason or None,
            )

    def edit_event(self, token: str, ref: EventRef, draft: EventDraft) -> None:
        """Draft/rejected basics may change; a published event cannot bypass re-review."""
        with self.database.transaction() as connection:
            actor, event = self.editable_event(connection, token, ref)
            Event(UUID(event.id), UUID(event.owner_user_id), draft.name, draft.category)
            self.change_event(
                connection,
                event,
                name=draft.name.strip(),
                category=draft.category.strip(),
                description=draft.description,
            )
            write_audit(
                connection,
                actor,
                "event.draft_updated",
                event.id,
                details={"name": draft.name, "category": draft.category},
            )

    def update_description(self, token: str, ref: EventRef, description: str) -> None:
        """Only the non-core description may be changed directly after publication."""
        with self.database.transaction() as connection:
            actor = self.auth.actor(connection, token, lock=True)
            event = self.locked_event(connection, ref)
            if not self.can_manage(actor, event.id):
                raise AccessDenied("没有该活动的管理权限。")
            if event.status != EventStatus.PUBLISHED:
                raise StateConflict("该入口仅用于已发布活动的简介修改。")
            self.change_event(connection, event, description=description)
            write_audit(
                connection,
                actor,
                "event.description_updated",
                event.id,
                details={"before": event.description, "after": description},
            )

    def add_session(self, token: str, ref: EventRef, draft: SessionDraft) -> str:
        """Persist a complete session; no stock or orders are created here."""
        session_id = str(uuid4())
        with self.database.transaction() as connection:
            actor, event = self.editable_event(connection, token, ref)
            Session(
                UUID(session_id),
                UUID(event.id),
                draft.starts_at,
                draft.ends_at,
                draft.sales_opens_at,
                draft.sales_closes_at,
                draft.capacity,
            )
            if not draft.city.strip() or not draft.venue.strip():
                raise ApplicationError("城市和场地不能为空。")
            connection.execute(
                SESSIONS.insert().values(
                    id=session_id,
                    event_id=event.id,
                    city=draft.city.strip(),
                    venue=draft.venue.strip(),
                    starts_at=draft.starts_at,
                    ends_at=draft.ends_at,
                    sales_opens_at=draft.sales_opens_at,
                    sales_closes_at=draft.sales_closes_at,
                    capacity=draft.capacity,
                    waitlist_enabled=draft.waitlist_enabled,
                    transfer_enabled=draft.transfer_enabled,
                )
            )
            self.change_event(connection, event)
            write_audit(
                connection,
                actor,
                "session.created",
                event.id,
                details={"session_id": session_id, "capacity": draft.capacity},
            )
        return session_id

    def add_zone(self, token: str, ref: EventRef, session_id: str, name: str, capacity: int) -> str:
        """Region capacities must fit the session capacity, including other regions."""
        require_capacity(capacity)
        if not name.strip() or len(name) > 128:
            raise ApplicationError("区域名称应为1～128个字符。")
        zone_id = str(uuid4())
        with self.database.transaction() as connection:
            actor, event = self.editable_event(connection, token, ref)
            session = self._session(connection, event.id, session_id)
            zones = (
                connection.execute(
                    select(SESSION_ZONES.c.capacity).where(SESSION_ZONES.c.session_id == session.id)
                )
                .scalars()
                .all()
            )
            venue_capacity = connection.execute(
                select(SESSION_POLICIES.c.venue_capacity).where(
                    SESSION_POLICIES.c.session_id == session.id
                )
            ).scalar_one_or_none()
            if sum(zones) + capacity > (
                venue_capacity if venue_capacity is not None else session.capacity
            ):
                raise ApplicationError("区域总容量不能超过场馆实际总容量。")
            connection.execute(
                SESSION_ZONES.insert().values(
                    id=zone_id, session_id=session.id, name=name.strip(), capacity=capacity
                )
            )
            self.change_event(connection, event)
            write_audit(
                connection,
                actor,
                "zone.created",
                event.id,
                details={"zone_id": zone_id, "capacity": capacity},
            )
        return zone_id

    @staticmethod
    def _session(connection, event_id: str, session_id: str):
        """Session."""
        session = connection.execute(
            select(SESSIONS).where(
                SESSIONS.c.id == parse_uuid(session_id), SESSIONS.c.event_id == event_id
            )
        ).first()
        if session is None:
            raise ApplicationError("场次不存在或不属于当前活动。")
        return session

    def add_ticket_type(
        self, token: str, ref: EventRef, session_id: str, draft: TicketTypeDraft
    ) -> str:
        """Prevent aggregate type capacity from exceeding session/region limits."""
        type_id = str(uuid4())
        with self.database.transaction() as connection:
            actor, event = self.editable_event(connection, token, ref)
            session = self._session(connection, event.id, session_id)
            TicketType(UUID(type_id), UUID(session.id), draft.name, draft.capacity, draft.price)
            if cents(draft.price) != draft.price:
                raise ApplicationError("人民币价格最多保留两位小数。")
            if not draft.rules:
                raise ApplicationError("请填写票种规则说明。")
            if draft.rules.get("seat_required") and not draft.zone_id:
                raise ApplicationError("选座票种必须指定区域。")
            types = connection.execute(
                select(TICKET_TYPES).where(TICKET_TYPES.c.session_id == session.id)
            ).all()
            if sum(item.capacity for item in types) + draft.capacity > session.capacity:
                raise ApplicationError("票种总容量不能超过场次容量。")
            if draft.zone_id:
                zone = connection.execute(
                    select(SESSION_ZONES).where(
                        SESSION_ZONES.c.id == parse_uuid(draft.zone_id),
                        SESSION_ZONES.c.session_id == session.id,
                    )
                ).first()
                if (
                    zone is None
                    or sum(item.capacity for item in types if item.zone_id == draft.zone_id)
                    + draft.capacity
                    > zone.capacity
                ):
                    raise ApplicationError("区域不匹配或该区域的票种总容量超限。")
            connection.execute(
                TICKET_TYPES.insert().values(
                    id=type_id,
                    session_id=session.id,
                    zone_id=draft.zone_id,
                    name=draft.name.strip(),
                    capacity=draft.capacity,
                    price=draft.price,
                    rules=draft.rules,
                )
            )
            self.change_event(connection, event)
            write_audit(
                connection,
                actor,
                "ticket_type.created",
                event.id,
                details={"ticket_type_id": type_id, "price": str(draft.price)},
            )
        return type_id

    def add_seat(self, token: str, ref: EventRef, session_id: str, zone_id: str, label: str) -> str:
        """Seats are configured only before review and stay within the region."""
        if not label.strip() or len(label) > 128:
            raise ApplicationError("座位名称应为1～128个字符。")
        seat_id = str(uuid4())
        with self.database.transaction() as connection:
            actor, event = self.editable_event(connection, token, ref)
            session = self._session(connection, event.id, session_id)
            zone = connection.execute(
                select(SESSION_ZONES).where(
                    SESSION_ZONES.c.id == parse_uuid(zone_id),
                    SESSION_ZONES.c.session_id == session.id,
                )
            ).first()
            seats = connection.execute(
                select(SESSION_SEATS.c.id).where(SESSION_SEATS.c.zone_id == zone_id)
            ).all()
            if zone is None or len(seats) >= zone.capacity:
                raise ApplicationError("区域不存在或座位数量已达到区域容量。")
            connection.execute(
                SESSION_SEATS.insert().values(
                    id=seat_id, session_id=session.id, zone_id=zone_id, label=label.strip()
                )
            )
            self.change_event(connection, event)
            write_audit(
                connection,
                actor,
                "seat.created",
                event.id,
                details={"seat_id": seat_id, "label": label},
            )
        return seat_id

    @staticmethod
    def _validate_submission(connection, event_id: str) -> None:
        """Validate submission."""
        sessions = connection.execute(select(SESSIONS).where(SESSIONS.c.event_id == event_id)).all()
        if not sessions:
            raise ApplicationError("提交审核前至少添加一个场次。")
        for session in sessions:
            types = connection.execute(
                select(TICKET_TYPES).where(TICKET_TYPES.c.session_id == session.id)
            ).all()
            if not types or sum(item.capacity for item in types) > session.capacity:
                raise ApplicationError("每个场次必须有票种，且票种总容量不能超限。")

    def submit_review(self, token: str, ref: EventRef, publish_at: datetime) -> None:
        """Submit the whole immutable draft aggregate, not one ticket type at a time."""
        require_aware(publish_at)
        with self.database.transaction() as connection:
            actor, event = self.editable_event(connection, token, ref)
            self._validate_submission(connection, event.id)
            self.change_event(
                connection, event, status=EventStatus.REVIEWING, publish_at=publish_at
            )
            write_audit(
                connection,
                actor,
                "event.review_submitted",
                event.id,
                details={"publish_at": publish_at.isoformat(), "from": event.status},
            )

    def review(self, token: str, ref: EventRef, approve: bool, reason: str = "") -> None:
        """Only an administrator can approve or reject the complete submitted version."""
        with self.database.transaction() as connection:
            actor = self.auth.require_admin(connection, token)
            event = self.locked_event(connection, ref)
            if event.status != EventStatus.REVIEWING:
                raise StateConflict("活动当前不处于待审核状态。")
            if not approve and not reason.strip():
                raise ApplicationError("驳回活动必须填写具体原因。")
            self._validate_submission(connection, event.id)
            target = EventStatus.APPROVED if approve else EventStatus.REJECTED
            self.change_event(connection, event, status=target)
            write_audit(
                connection,
                actor,
                "event.review_approved" if approve else "event.review_rejected",
                event.id,
                details={"from": event.status, "to": target},
                reason=reason or None,
            )

    def publish(self, token: str, ref: EventRef) -> None:
        """Explicit administrator publication also handles a missed plan without guessing."""
        with self.database.transaction() as connection:
            actor = self.auth.require_admin(connection, token)
            event = self.locked_event(connection, ref)
            if event.status != EventStatus.APPROVED:
                raise StateConflict("仅审核通过的活动可以发布。")
            if event.publish_at is not None and utc_now() < event.publish_at:
                raise StateConflict("尚未到计划发布时间，不能提前发布。")
            self._validate_submission(connection, event.id)
            self.change_event(connection, event, status=EventStatus.PUBLISHED)
            write_audit(
                connection,
                actor,
                "event.published",
                event.id,
                details={"mode": "administrator_explicit"},
            )

    def withdraw(self, token: str, ref: EventRef, reason: str) -> None:
        """Withdrawal hides new sales; it does not silently cancel existing tickets."""
        if not reason.strip():
            raise ApplicationError("下架必须填写原因。")
        with self.database.transaction() as connection:
            actor = self.auth.require_admin(connection, token)
            event = self.locked_event(connection, ref)
            if event.status != EventStatus.PUBLISHED:
                raise StateConflict("仅已发布活动可以下架。")
            self.change_event(connection, event, status=EventStatus.WITHDRAWN)
            write_audit(connection, actor, "event.withdrawn", event.id, reason=reason)

    def publish_due(self, since: datetime, until: datetime) -> int:
        """Cover only the live scheduler's interval; missed plans need explicit admin action."""
        require_aware(since)
        require_aware(until)
        count = 0
        with self.database.transaction() as connection:
            candidates = (
                connection.execute(
                    select(EVENTS.c.id)
                    .where(
                        EVENTS.c.status == EventStatus.APPROVED,
                        EVENTS.c.publish_at > since,
                        EVENTS.c.publish_at <= until,
                        EVENTS.c.updated_at <= EVENTS.c.publish_at,
                    )
                    .order_by(EVENTS.c.id)
                )
                .scalars()
                .all()
            )
            for event_id in candidates:
                event = connection.execute(
                    select(EVENTS).where(EVENTS.c.id == event_id).with_for_update()
                ).one()
                if (
                    event.status != EventStatus.APPROVED
                    or event.publish_at is None
                    or not since < event.publish_at <= until
                    or event.updated_at > event.publish_at
                ):
                    continue
                self._validate_submission(connection, event.id)
                self.change_event(connection, event, status=EventStatus.PUBLISHED)
                write_audit(
                    connection, None, "event.published", event.id, details={"mode": "live_schedule"}
                )
                count += 1
        return count

    def set_role(self, token: str, grant: ScopedGrant, *, enabled: bool) -> None:
        """Grant/revoke only the chosen event or session; never global ordinary roles."""
        with self.database.transaction() as connection:
            actor = self.auth.require_admin(connection, token)
            target = connection.execute(
                select(USERS).where(USERS.c.id == parse_uuid(grant.user_id)).with_for_update()
            ).first()
            if target is None or target.account_kind != AccountKind.ORDINARY:
                raise ApplicationError("只能为普通账号分配组织者或检票人员权限。")
            if grant.role == Role.ORGANIZER:
                scope_column, scope_table = ROLE_GRANTS.c.event_id, EVENTS
            elif grant.role == Role.CHECKER:
                scope_column, scope_table = ROLE_GRANTS.c.session_id, SESSIONS
            else:
                raise ApplicationError("该入口只分配组织者或检票人员权限。")
            scope_id = parse_uuid(grant.scope_id)
            if (
                connection.execute(
                    select(scope_table.c.id).where(scope_table.c.id == scope_id)
                ).first()
                is None
            ):
                raise ApplicationError("授权范围不存在。")
            clause = (ROLE_GRANTS.c.user_id == target.id) & (scope_column == scope_id)
            existing = connection.execute(select(ROLE_GRANTS.c.id).where(clause)).first()
            if enabled and not existing:
                connection.execute(
                    ROLE_GRANTS.insert().values(
                        user_id=target.id, role=grant.role, **{scope_column.name: scope_id}
                    )
                )
            elif not enabled and existing:
                connection.execute(ROLE_GRANTS.delete().where(clause))
            write_audit(
                connection,
                actor,
                "role.granted" if enabled else "role.revoked",
                scope_id,
                object_type="role_grant",
                details={"user_id": target.id, "role": grant.role},
            )

    def list_events(self, token: str) -> list[dict]:
        """An ordinary account sees its requests and currently authorized activities."""
        with self.database.transaction() as connection:
            actor = self.auth.actor(connection, token)
            statement = select(EVENTS).order_by(EVENTS.c.updated_at.desc())
            if not actor.can_access(Role.ADMINISTRATOR):
                granted = [str(grant.event_id) for grant in actor.grants if grant.event_id]
                statement = statement.where(
                    or_(EVENTS.c.owner_user_id == str(actor.id), EVENTS.c.id.in_(granted))
                )
            return [dict(row) for row in connection.execute(statement.limit(200)).mappings()]

    def public_events(self, keyword: str = "", category: str = "", city: str = "") -> list[dict]:
        """SQL parameters and publication filtering apply even when no user is logged in."""
        with self.database.transaction() as connection:
            statement = select(
                EVENTS.c.id,
                EVENTS.c.name,
                EVENTS.c.category,
                EVENTS.c.description,
                EVENTS.c.publish_at,
            ).where(EVENTS.c.status == EventStatus.PUBLISHED)
            if keyword.strip():
                statement = statement.where(
                    EVENTS.c.name.contains(keyword.strip(), autoescape=True)
                )
            if category.strip():
                statement = statement.where(EVENTS.c.category == category.strip())
            if city.strip():
                statement = statement.where(
                    EVENTS.c.id.in_(
                        select(SESSIONS.c.event_id).where(SESSIONS.c.city == city.strip())
                    )
                )
            return [
                dict(row)
                for row in connection.execute(
                    statement.order_by(EVENTS.c.publish_at.desc()).limit(200)
                ).mappings()
            ]

    def detail(self, token: str, event_id: str) -> dict:
        """Applicants can read their own request, but cannot edit it without a grant."""
        with self.database.transaction() as connection:
            actor = self.auth.actor(connection, token)
            event = connection.execute(
                select(EVENTS).where(EVENTS.c.id == parse_uuid(event_id))
            ).first()
            if event is None or not (
                self.can_manage(actor, event.id) or event.owner_user_id == str(actor.id)
            ):
                raise AccessDenied("没有该活动的查看权限。")
            sessions = (
                connection.execute(
                    select(SESSIONS)
                    .where(SESSIONS.c.event_id == event.id)
                    .order_by(SESSIONS.c.starts_at)
                )
                .mappings()
                .all()
            )
            session_ids = [row["id"] for row in sessions]
            data = dict(zip(EVENTS.c.keys(), event))
            data["can_manage"] = self.can_manage(actor, event.id)
            data["sessions"] = [dict(row) for row in sessions]
            venue_capacities = dict(
                connection.execute(
                    select(SESSION_POLICIES.c.session_id, SESSION_POLICIES.c.venue_capacity).where(
                        SESSION_POLICIES.c.session_id.in_(session_ids)
                    )
                ).all()
            )
            for row in data["sessions"]:
                row["venue_capacity"] = venue_capacities.get(row["id"], row["capacity"])
            for name, table in (
                ("types", TICKET_TYPES),
                ("zones", SESSION_ZONES),
                ("seats", SESSION_SEATS),
            ):
                data[name] = [
                    dict(row)
                    for row in connection.execute(
                        select(table).where(table.c.session_id.in_(session_ids))
                    ).mappings()
                ]
            feedback = connection.execute(
                select(AUDIT_LOGS.c.reason)
                .where(
                    AUDIT_LOGS.c.object_id == event.id,
                    AUDIT_LOGS.c.action.in_(["event.creation_rejected", "event.review_rejected"]),
                )
                .order_by(AUDIT_LOGS.c.created_at.desc())
                .limit(1)
            ).scalar()
            data["feedback"] = feedback or ""
            extra = connection.execute(
                select(EVENT_DETAILS.c.content).where(EVENT_DETAILS.c.event_id == event.id)
            ).scalar_one_or_none()
            data["metadata"] = extra or {}
            return data

    def public_detail(self, event_id: str) -> dict:
        """An old list selection cannot reveal an unpublished or withdrawn activity."""
        with self.database.transaction() as connection:
            event = (
                connection.execute(
                    select(
                        EVENTS.c.id, EVENTS.c.name, EVENTS.c.category, EVENTS.c.description
                    ).where(
                        EVENTS.c.id == parse_uuid(event_id),
                        EVENTS.c.status == EventStatus.PUBLISHED,
                    )
                )
                .mappings()
                .first()
            )
            if event is None:
                raise ApplicationError("活动当前未公开或已下架，请刷新列表。")
            sessions = (
                connection.execute(select(SESSIONS).where(SESSIONS.c.event_id == event_id))
                .mappings()
                .all()
            )
            types = (
                connection.execute(
                    select(TICKET_TYPES).where(
                        TICKET_TYPES.c.session_id.in_([row["id"] for row in sessions])
                    )
                )
                .mappings()
                .all()
            )
            metadata = connection.execute(
                select(EVENT_DETAILS.c.content).where(EVENT_DETAILS.c.event_id == event_id)
            ).scalar_one_or_none()
            images = (
                connection.execute(
                    select(EVENT_MEDIA.c.id, EVENT_MEDIA.c.label).where(
                        EVENT_MEDIA.c.event_id == event_id
                    )
                )
                .mappings()
                .all()
            )
            return {
                **event,
                "sessions": [dict(row) for row in sessions],
                "types": [dict(row) for row in types],
                "metadata": metadata or {},
                "images": [dict(row) for row in images],
            }

    def public_images(self, event_id: str) -> list[dict]:
        """Image bytes are fetched explicitly and only for a currently public activity."""
        with self.database.transaction() as connection:
            event = connection.execute(
                select(EVENTS.c.id).where(
                    EVENTS.c.id == parse_uuid(event_id), EVENTS.c.status == EventStatus.PUBLISHED
                )
            ).first()
            if not event:
                raise ApplicationError("该活动当前未公开，不能读取宣传图。")
            return [
                dict(row)
                for row in connection.execute(
                    select(EVENT_MEDIA.c.label, EVENT_MEDIA.c.content).where(
                        EVENT_MEDIA.c.event_id == event.id
                    )
                ).mappings()
            ]

    def audit_logs(self, token: str, object_id: str = "", action: str = "") -> list[dict]:
        """Only administrators can query raw audit history; no edit/delete API exists."""
        with self.database.transaction() as connection:
            self.auth.require_admin(connection, token)
            statement = (
                select(AUDIT_LOGS, USERS.c.username.label("actor_name"))
                .outerjoin(USERS, USERS.c.id == AUDIT_LOGS.c.actor_user_id)
                .order_by(AUDIT_LOGS.c.created_at.desc())
            )
            if object_id.strip():
                statement = statement.where(AUDIT_LOGS.c.object_id == object_id.strip())
            if action.strip():
                statement = statement.where(
                    AUDIT_LOGS.c.action.contains(action.strip(), autoescape=True)
                )
            return [dict(row) for row in connection.execute(statement.limit(200)).mappings()]
