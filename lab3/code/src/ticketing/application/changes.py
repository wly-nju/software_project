"""Draft editing and published core-change review share one whole-catalog validator."""

from datetime import datetime
from decimal import Decimal
import json
from uuid import UUID, uuid4

from sqlalchemy import select

from ticketing.application.catalog import EventRef
from ticketing.application.context import AccessDenied, ApplicationError, parse_uuid, write_audit
from ticketing.application.workflow import TicketWorkflow, cents
from ticketing.domain.catalog import EventStatus, SalesStatus, Session, TicketType
from ticketing.domain.common import StateConflict, require_capacity
from ticketing.infrastructure.tables import (
    EVENTS,
    METADATA,
    SESSION_SEATS,
    SESSION_ZONES,
    SESSIONS,
    TICKETS,
    TICKET_TYPES,
)
from ticketing.infrastructure.tables.workflows import (
    CHANGE_REQUESTS,
    EVENT_DETAILS,
    EVENT_MEDIA,
    SESSION_POLICIES,
)

TABLES = {
    "sessions": SESSIONS,
    "ticket_types": TICKET_TYPES,
    "zones": SESSION_ZONES,
    "seats": SESSION_SEATS,
}
FIELDS = {
    "sessions": {
        "city",
        "venue",
        "starts_at",
        "ends_at",
        "sales_opens_at",
        "sales_closes_at",
        "capacity",
        "waitlist_enabled",
        "transfer_enabled",
    },
    "ticket_types": {"name", "capacity", "price", "enabled", "rules", "zone_id"},
    "zones": {"name", "capacity"},
    "seats": {"label", "zone_id"},
}
META_FIELDS = {
    "hosts",
    "artists",
    "traffic",
    "notice",
    "realname_rule",
    "purchase_limit",
    "refund_note",
}


class ChangeService(TicketWorkflow):
    """Review pauses new allocation, while historical quotes and existing payment terms survive."""

    def __init__(self, store, catalog) -> None:
        """Init."""
        super().__init__(store)
        self.catalog = catalog

    def apply_draft(self, token: str, ref: EventRef, payload: dict) -> None:
        """Apply draft."""
        with self.database.transaction() as connection:
            actor, event = self.catalog.editable_event(connection, token, ref)
            prepared = self.prepare(connection, event, payload)
            self.validate(connection, event, prepared)
            self.persist(connection, event, prepared)
            write_audit(
                connection,
                actor,
                "catalog.draft_edited",
                event.id,
                details={"sections": sorted(payload)},
            )

    def request(self, token: str, ref: EventRef, payload: dict, reason: str) -> str:
        """Request."""
        if not reason.strip():
            raise ApplicationError("核心变更须填写原因。")
        with self.database.transaction() as connection:
            actor = self.auth.actor(connection, token)
            event = self.catalog.locked_event(connection, ref)
            sessions = connection.execute(
                select(SESSIONS)
                .where(SESSIONS.c.event_id == event.id)
                .order_by(SESSIONS.c.id)
                .with_for_update()
            ).all()
            if not sessions:
                raise StateConflict("活动还没有场次，请先完成草稿配置。")
            self.manage(actor, sessions[0])
            if event.status != EventStatus.PUBLISHED:
                raise StateConflict("只有已发布活动通过本入口申请核心变更。")
            pending = connection.execute(
                select(CHANGE_REQUESTS)
                .where(
                    CHANGE_REQUESTS.c.event_id == event.id,
                    CHANGE_REQUESTS.c.state.in_(["pending", "rejected"]),
                )
                .with_for_update()
            ).first()
            if pending and pending.state == "pending":
                raise StateConflict("已有待审核变更，不能同时提交另一份。")
            prepared = self.prepare(connection, event, payload)
            self.validate(connection, event, prepared)
            canonical = json.loads(json.dumps(payload, default=str))
            previous = (
                pending.previous_sales
                if pending
                else {row.id: row.sales_status for row in sessions}
            )
            if pending:
                change_id = pending.id
                connection.execute(
                    CHANGE_REQUESTS.update()
                    .where(CHANGE_REQUESTS.c.id == change_id)
                    .values(payload=canonical, reason=reason, state="pending", review_reason=None)
                )
            else:
                change_id = str(uuid4())
                connection.execute(
                    CHANGE_REQUESTS.insert().values(
                        id=change_id,
                        event_id=event.id,
                        applicant_id=str(actor.id),
                        payload=canonical,
                        previous_sales=previous,
                        reason=reason,
                    )
                )
            for session in sessions:
                if session.sales_status not in {SalesStatus.CANCELLED, SalesStatus.ENDED}:
                    connection.execute(
                        SESSIONS.update()
                        .where(SESSIONS.c.id == session.id)
                        .values(sales_status=SalesStatus.PAUSED, version=SESSIONS.c.version + 1)
                    )
            self.catalog.change_event(connection, event)
            write_audit(
                connection,
                actor,
                "catalog.change_requested",
                change_id,
                object_type="change",
                reason=reason,
                details={"event_id": event.id},
            )
            return change_id

    def decide(self, token: str, change_id: str, approve: bool, reason: str = "") -> None:
        """Decide."""
        with self.database.transaction() as connection:
            actor = self.auth.require_admin(connection, token)
            hint = connection.execute(
                select(CHANGE_REQUESTS).where(CHANGE_REQUESTS.c.id == parse_uuid(change_id))
            ).one()
            event = connection.execute(
                select(EVENTS).where(EVENTS.c.id == hint.event_id).with_for_update()
            ).one()
            sessions = connection.execute(
                select(SESSIONS)
                .where(SESSIONS.c.event_id == event.id)
                .order_by(SESSIONS.c.id)
                .with_for_update()
            ).all()
            change = connection.execute(
                select(CHANGE_REQUESTS).where(CHANGE_REQUESTS.c.id == hint.id).with_for_update()
            ).one()
            if change.state != "pending":
                raise StateConflict("该核心变更已处理。")
            if not approve and not reason.strip():
                raise ApplicationError("驳回核心变更须填写原因。")
            if approve:
                prepared = self.prepare(connection, event, change.payload)
                self.validate(connection, event, prepared)
                self.persist(connection, event, prepared)
                self.restore_sales(connection, sessions, change.previous_sales)
                for session in sessions:
                    self.tell_affected(
                        connection,
                        session.id,
                        "活动核心信息已变更",
                        change.reason + "；原订单成交及规则快照保留，请查看新安排。",
                    )
                    self.store.rebalance(connection, session.id)
            connection.execute(
                CHANGE_REQUESTS.update()
                .where(CHANGE_REQUESTS.c.id == change.id)
                .values(
                    state="approved" if approve else "rejected",
                    review_reason=reason,
                    reviewer_id=str(actor.id),
                )
            )
            write_audit(
                connection,
                actor,
                "catalog.change_approved" if approve else "catalog.change_rejected",
                change.id,
                object_type="change",
                reason=reason,
            )

    def abandon(self, token: str, change_id: str) -> None:
        """Abandon."""
        with self.database.transaction() as connection:
            actor = self.auth.actor(connection, token)
            hint = connection.execute(
                select(CHANGE_REQUESTS).where(CHANGE_REQUESTS.c.id == parse_uuid(change_id))
            ).one()
            event = connection.execute(
                select(EVENTS).where(EVENTS.c.id == hint.event_id).with_for_update()
            ).one()
            sessions = connection.execute(
                select(SESSIONS)
                .where(SESSIONS.c.event_id == event.id)
                .order_by(SESSIONS.c.id)
                .with_for_update()
            ).all()
            self.manage(actor, sessions[0])
            change = connection.execute(
                select(CHANGE_REQUESTS).where(CHANGE_REQUESTS.c.id == hint.id).with_for_update()
            ).one()
            if change.state not in {"pending", "rejected"}:
                raise StateConflict("仅待审核或驳回的核心变更可以放弃。")
            self.restore_sales(connection, sessions, change.previous_sales)
            connection.execute(
                CHANGE_REQUESTS.update()
                .where(CHANGE_REQUESTS.c.id == change.id)
                .values(state="abandoned")
            )
            self.catalog.change_event(connection, event)
            write_audit(
                connection, actor, "catalog.change_abandoned", change.id, object_type="change"
            )
            for session in sessions:
                self.store.rebalance(connection, session.id)

    @staticmethod
    def restore_sales(connection, sessions, previous):
        """Restore sales."""
        for session in sessions:
            current = connection.execute(
                select(SESSIONS.c.sales_status).where(SESSIONS.c.id == session.id).with_for_update()
            ).scalar_one()
            if current not in {SalesStatus.CANCELLED, SalesStatus.ENDED}:
                connection.execute(
                    SESSIONS.update()
                    .where(SESSIONS.c.id == session.id)
                    .values(
                        sales_status=previous.get(session.id, SalesStatus.SCHEDULED),
                        version=SESSIONS.c.version + 1,
                    )
                )

    def prepare(self, connection, event, payload: dict) -> dict:
        """Build a complete proposed aggregate without changing a persisted field."""
        allowed = set(TABLES) | {
            "event",
            "metadata",
            "remove_seats",
            "remove_types",
            "remove_sessions",
            "venue_capacities",
        }
        if not isinstance(payload, dict) or not payload or set(payload) - allowed:
            raise ApplicationError("变更内容须为非空对象，且只包含支持的资料字段。")
        if set(payload.get("event", {})) - {"name", "category"}:
            raise ApplicationError("活动核心基本字段只支持名称和分类。")
        prepared = {
            "event": {"name": event.name, "category": event.category, **payload.get("event", {})},
            "metadata": payload.get("metadata"),
            "remove": {},
            "venue_capacities": payload.get("venue_capacities", {}),
        }
        session_ids = list(
            connection.execute(
                select(SESSIONS.c.id).where(SESSIONS.c.event_id == event.id)
            ).scalars()
        )
        for name, table in TABLES.items():
            criterion = (
                table.c.event_id == event.id
                if name == "sessions"
                else table.c.session_id.in_(session_ids)
            )
            rows = connection.execute(
                select(table).where(criterion).order_by(table.c.id).with_for_update()
            ).mappings()
            prepared[name] = {row["id"]: dict(row) for row in rows}
            for entry in payload.get(name, []):
                if not isinstance(entry, dict) or set(entry) - FIELDS[name] - {"id", "session_id"}:
                    raise ApplicationError("资料明细含不支持的字段。")
                identifier = parse_uuid(entry["id"]) if entry.get("id") else str(uuid4())
                existing = prepared[name].get(identifier)
                if existing is None:
                    if name == "sessions":
                        merged = {
                            "id": identifier,
                            "event_id": event.id,
                            "sales_status": SalesStatus.SCHEDULED,
                            "waitlist_enabled": False,
                            "transfer_enabled": False,
                        }
                    else:
                        if entry.get("session_id") not in session_ids:
                            raise ApplicationError("新增明细须关联本活动的既有场次。")
                        merged = {"id": identifier, "session_id": entry["session_id"]}
                        if name == "ticket_types":
                            merged.update(enabled=True, zone_id=None)
                else:
                    merged = dict(existing)
                    if entry.get("session_id") and entry["session_id"] != merged.get("session_id"):
                        raise ApplicationError("已有明细不得改绑场次。")
                merged.update({key: value for key, value in entry.items() if key in FIELDS[name]})
                if name == "sessions":
                    for key in ("starts_at", "ends_at", "sales_opens_at", "sales_closes_at"):
                        if isinstance(merged.get(key), str):
                            merged[key] = datetime.fromisoformat(merged[key])
                if name == "ticket_types":
                    merged["price"] = Decimal(str(merged["price"]))
                prepared[name][identifier] = merged
            if name == "sessions":
                session_ids = list(prepared[name])
        for label, target in (
            ("remove_seats", "seats"),
            ("remove_types", "ticket_types"),
            ("remove_sessions", "sessions"),
        ):
            ids = [parse_uuid(value) for value in payload.get(label, [])]
            for identifier in ids:
                if identifier not in prepared[target]:
                    raise ApplicationError("删除对象不属于当前活动。")
                if target != "sessions":
                    column = TICKETS.c.seat_id if target == "seats" else TICKETS.c.ticket_type_id
                    if connection.execute(
                        select(TICKETS.c.id).where(column == identifier).limit(1)
                    ).first():
                        raise StateConflict(
                            "有过订单的票种或座位必须保留历史关联；票种可设置停售。"
                        )
                else:
                    self.assert_session_deletable(connection, identifier)
                    for name in ("ticket_types", "seats", "zones"):
                        child_ids = [
                            key
                            for key, value in prepared[name].items()
                            if value["session_id"] == identifier
                        ]
                        prepared["remove"].setdefault(name, []).extend(child_ids)
                        for key in child_ids:
                            del prepared[name][key]
                del prepared[target][identifier]
            prepared["remove"].setdefault(target, []).extend(ids)
        return prepared

    @staticmethod
    def assert_session_deletable(connection, session_id):
        """Assert session deletable."""
        configuration = {"ticket_types", "session_zones", "session_seats", "session_policies"}
        for table in METADATA.tables.values():
            if table.name in configuration:
                continue
            for foreign in table.foreign_keys:
                if foreign.column.table.name == "sessions":
                    if connection.execute(
                        select(foreign.parent).where(foreign.parent == session_id).limit(1)
                    ).first():
                        raise StateConflict("场次已有业务或授权历史，不可物理删除；请走取消流程。")

    def validate(self, connection, event, data):
        """Validate."""
        if not data["event"]["name"].strip() or not data["event"]["category"].strip():
            raise ApplicationError("活动名称和分类不能为空。")
        if event.status == EventStatus.PUBLISHED and not data["sessions"]:
            raise StateConflict("已发布活动至少保留一个场次；全部终止请走取消流程。")
        if data["metadata"] is not None and (
            not isinstance(data["metadata"], dict) or set(data["metadata"]) - META_FIELDS
        ):
            raise ApplicationError("附加资料含不支持的字段。")
        claims = self.store.current_claims
        for session in data["sessions"].values():
            Session(
                UUID(session["id"]),
                UUID(event.id),
                session["starts_at"],
                session["ends_at"],
                session["sales_opens_at"],
                session["sales_closes_at"],
                session["capacity"],
            )
            if not session["city"].strip() or not session["venue"].strip():
                raise ApplicationError("城市和场馆不能为空。")
            existing = connection.execute(
                select(SESSION_POLICIES).where(SESSION_POLICIES.c.session_id == session["id"])
            ).first()
            stored_capacity = connection.execute(
                select(SESSIONS.c.capacity).where(SESSIONS.c.id == session["id"])
            ).scalar_one_or_none()
            venue = data["venue_capacities"].get(
                session["id"],
                (
                    existing.venue_capacity
                    if existing
                    else stored_capacity if stored_capacity is not None else session["capacity"]
                ),
            )
            require_capacity(venue)
            if session["capacity"] > venue:
                raise StateConflict("场次容量不能超过确认的场馆总容量。")
            current = claims(connection, session["id"])
            if session["capacity"] < len(current):
                raise StateConflict("场次容量不能低于有效、待支付和退票中实际占位。")
            zones = [row for row in data["zones"].values() if row["session_id"] == session["id"]]
            types = [
                row for row in data["ticket_types"].values() if row["session_id"] == session["id"]
            ]
            if (
                sum(row["capacity"] for row in zones) > venue
                or sum(row["capacity"] for row in types) > session["capacity"]
            ):
                raise StateConflict("区域合计不能超过场馆总量，票种合计不能超过场次可售容量。")
            if event.status == EventStatus.PUBLISHED and not types:
                raise StateConflict("已发布场次至少保留一个票种；有历史票种可停售。")
            for zone in zones:
                require_capacity(zone["capacity"])
                if (
                    sum(row.zone_id == zone["id"] for row in current) > zone["capacity"]
                    or sum(row["capacity"] for row in types if row.get("zone_id") == zone["id"])
                    > zone["capacity"]
                    or sum(row["zone_id"] == zone["id"] for row in data["seats"].values())
                    > zone["capacity"]
                ):
                    raise StateConflict("区域容量低于占位、票种合计或已有座位数。")
            for item in types:
                TicketType(
                    UUID(item["id"]),
                    UUID(session["id"]),
                    item["name"],
                    item["capacity"],
                    item["price"],
                )
                if cents(item["price"]) != item["price"] or not isinstance(item.get("rules"), dict):
                    raise ApplicationError("新票价须为最多两位小数，票种规则须为对象。")
                if item["capacity"] < sum(row.ticket_type_id == item["id"] for row in current):
                    raise StateConflict("票种容量不能低于当前占位。")
                if item.get("zone_id") and item["zone_id"] not in {zone["id"] for zone in zones}:
                    raise StateConflict("票种区域不属于同场次。")
                if item["rules"].get("seat_required") and not item.get("zone_id"):
                    raise StateConflict("选座票必须关联区域。")
                old = connection.execute(
                    select(TICKET_TYPES).where(TICKET_TYPES.c.id == item["id"])
                ).first()
                if old and (
                    old.zone_id != item.get("zone_id")
                    or bool(old.rules.get("seat_required"))
                    != bool(item["rules"].get("seat_required"))
                ):
                    if connection.execute(
                        select(TICKETS.c.id).where(TICKETS.c.ticket_type_id == item["id"]).limit(1)
                    ).first():
                        raise StateConflict("有历史订单的票种不能改绑区域或切换选座模式。")
            for seat in [
                row for row in data["seats"].values() if row["session_id"] == session["id"]
            ]:
                if not seat["label"].strip() or seat["zone_id"] not in {
                    zone["id"] for zone in zones
                }:
                    raise ApplicationError("座位编号不能为空，且须位于同场次区域。")
                old = connection.execute(
                    select(SESSION_SEATS).where(SESSION_SEATS.c.id == seat["id"])
                ).first()
                if (
                    old
                    and (old.label != seat["label"] or old.zone_id != seat["zone_id"])
                    and connection.execute(
                        select(TICKETS.c.id).where(TICKETS.c.seat_id == seat["id"]).limit(1)
                    ).first()
                ):
                    raise StateConflict("有历史或当前占位的座位不能移除或改名改区。")

    def persist(self, connection, event, data):
        """Persist."""
        self.catalog.change_event(connection, event, **data["event"])
        if data["metadata"] is not None:
            old = connection.execute(
                select(EVENT_DETAILS).where(EVENT_DETAILS.c.event_id == event.id)
            ).first()
            value = {**(old.content if old else {}), **data["metadata"]}
            if old:
                connection.execute(
                    EVENT_DETAILS.update()
                    .where(EVENT_DETAILS.c.event_id == event.id)
                    .values(content=value)
                )
            else:
                connection.execute(EVENT_DETAILS.insert().values(event_id=event.id, content=value))
        for name in ("ticket_types", "seats", "zones", "sessions"):
            ids = data["remove"].get(name, [])
            if name == "sessions" and ids:
                connection.execute(
                    SESSION_POLICIES.delete().where(SESSION_POLICIES.c.session_id.in_(ids))
                )
            if ids:
                connection.execute(TABLES[name].delete().where(TABLES[name].c.id.in_(ids)))
        for name in ("sessions", "zones", "ticket_types", "seats"):
            table = TABLES[name]
            for identifier, row in data[name].items():
                existing = connection.execute(select(table).where(table.c.id == identifier)).first()
                values = {
                    key: value
                    for key, value in row.items()
                    if key in table.c and key not in {"id", "created_at", "updated_at", "version"}
                }
                if existing:
                    connection.execute(
                        table.update()
                        .where(table.c.id == identifier)
                        .values(**values, version=table.c.version + 1)
                    )
                else:
                    connection.execute(table.insert().values(id=identifier, **values))
                if name == "sessions":
                    policy = connection.execute(
                        select(SESSION_POLICIES).where(SESSION_POLICIES.c.session_id == identifier)
                    ).first()
                    venue = data["venue_capacities"].get(
                        identifier,
                        (
                            policy.venue_capacity
                            if policy
                            else existing.capacity if existing else row["capacity"]
                        ),
                    )
                    changes = {"venue_capacity": venue}
                    if existing and row["starts_at"] > existing.starts_at:
                        changes.update(
                            postponed_at=self.store.now(), previous_starts_at=existing.starts_at
                        )
                    if policy:
                        connection.execute(
                            SESSION_POLICIES.update()
                            .where(SESSION_POLICIES.c.session_id == identifier)
                            .values(**changes)
                        )
                    else:
                        connection.execute(
                            SESSION_POLICIES.insert().values(session_id=identifier, **changes)
                        )

    def metadata(self, token: str, ref: EventRef, content: dict) -> None:
        """Only copy/artist/traffic/notice is directly editable after publication."""
        if set(content) - {"hosts", "artists", "traffic", "notice"}:
            raise ApplicationError("实名、限购、退票等核心规则须重新审核。")
        with self.database.transaction() as connection:
            actor = self.auth.actor(connection, token)
            event = self.catalog.locked_event(connection, ref)
            if not self.catalog.can_manage(actor, event.id):
                raise AccessDenied("没有活动资料编辑权限。")
            if event.status not in {EventStatus.DRAFT, EventStatus.REJECTED, EventStatus.PUBLISHED}:
                raise StateConflict("当前审核阶段冻结资料，请等待审核结果。")
            if event.status == EventStatus.PUBLISHED and "hosts" in content:
                raise StateConflict("主承办方变更须提交核心修改审核。")
            old = connection.execute(
                select(EVENT_DETAILS).where(EVENT_DETAILS.c.event_id == event.id)
            ).first()
            value = {**(old.content if old else {}), **content}
            if old:
                connection.execute(
                    EVENT_DETAILS.update()
                    .where(EVENT_DETAILS.c.event_id == event.id)
                    .values(content=value)
                )
            else:
                connection.execute(EVENT_DETAILS.insert().values(event_id=event.id, content=value))
            self.catalog.change_event(connection, event)
            write_audit(
                connection,
                actor,
                "event.copy_updated",
                event.id,
                details={"fields": sorted(content)},
            )

    def upload_image(self, token: str, ref: EventRef, content: bytes, label: str) -> str:
        """Store validated picture bytes, never a remote fetch or arbitrary executable path."""
        from io import BytesIO  # pylint: disable=import-outside-toplevel
        from PIL import Image  # pylint: disable=import-outside-toplevel

        if len(content) > 8_000_000 or not content:
            raise ApplicationError("宣传图应为非空PNG/JPEG，单图不超过8MB。")
        try:
            with Image.open(BytesIO(content)) as image:
                if image.width * image.height > 16_000_000:
                    raise ValueError
                image.verify()
                kind = image.format
            if kind not in {"PNG", "JPEG"}:
                raise ValueError
        except (OSError, ValueError) as exc:
            raise ApplicationError("宣传图须为可读取的PNG或JPEG。") from exc
        with self.database.transaction() as connection:
            actor = self.auth.actor(connection, token)
            event = self.catalog.locked_event(connection, ref)
            if not self.catalog.can_manage(actor, event.id):
                raise AccessDenied("没有上传该活动宣传图的权限。")
            if event.status not in {EventStatus.DRAFT, EventStatus.REJECTED, EventStatus.PUBLISHED}:
                raise StateConflict("当前审核阶段冻结资料，请等待审核结果。")
            media_id = str(uuid4())
            connection.execute(
                EVENT_MEDIA.insert().values(
                    id=media_id,
                    event_id=event.id,
                    label=label[:128] or "宣传图",
                    mime_type="image/png" if kind == "PNG" else "image/jpeg",
                    content=content,
                )
            )
            self.catalog.change_event(connection, event)
            write_audit(
                connection, actor, "event.image_uploaded", event.id, details={"media_id": media_id}
            )
            return media_id

    def list(self, token: str, event_id: str) -> list[dict]:
        """List."""
        self.catalog.detail(token, parse_uuid(event_id))
        with self.database.transaction() as connection:
            return [
                dict(row)
                for row in connection.execute(
                    select(CHANGE_REQUESTS)
                    .where(CHANGE_REQUESTS.c.event_id == parse_uuid(event_id))
                    .order_by(CHANGE_REQUESTS.c.created_at.desc())
                ).mappings()
            ]
