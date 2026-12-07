"""Scoped roster/CSV, current versus historical statistics, and administrator audit archives."""

from collections import Counter
from datetime import datetime, timezone
import csv
import io
import json
from uuid import uuid4

from sqlalchemy import select

from ticketing.application.context import AccessDenied, ApplicationError, parse_uuid, write_audit
from ticketing.application.availability import InventoryView
from ticketing.application.workflow import TicketWorkflow
from ticketing.domain.access import Role
from ticketing.domain.catalog import EventStatus, SalesStatus
from ticketing.domain.orders import PaymentState, TicketState
from ticketing.infrastructure.tables import (
    ACTIVE_CLAIMS,
    AUDIT_LOGS,
    EVENTS,
    IDENTITIES,
    ORDERS,
    PAYMENTS,
    SESSIONS,
    TICKETS,
    TICKET_TYPES,
    USERS,
)
from ticketing.infrastructure.tables.workflows import (
    ABSENCES,
    CHECKINS,
    CORRECTIONS,
    OFFLINE_EVENTS,
    REMINDERS,
    WAIT_ENTRIES,
)

ROSTER_FIELDS = (
    "order_id",
    "ticket_id",
    "buyer",
    "spectator",
    "phone",
    "document",
    "event",
    "session_id",
    "starts_at",
    "venue",
    "ticket_type",
    "price",
    "state",
    "registered_at",
    "paid_at",
    "checked_at",
)


def export_cell(value) -> str:
    """CSV opened in spreadsheet software must not execute attacker-supplied formulas."""
    text = (
        value.isoformat()
        if isinstance(value, datetime)
        else str(value) if value is not None else ""
    )
    return "'" + text if text.lstrip().startswith(("=", "+", "-", "@")) else text


def csv_bytes(rows: list[dict], fields=ROSTER_FIELDS) -> bytes:
    """Csv bytes."""
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=fields, extrasaction="ignore")
    writer.writeheader()
    writer.writerows({key: export_cell(row.get(key)) for key in fields} for row in rows)
    return stream.getvalue().encode("utf-8-sig")


def parse_time(value: str) -> datetime:
    """Validate and normalize filter timestamps before binding them to MySQL."""
    try:
        timestamp = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ApplicationError("时间筛选须使用ISO格式，建议包含+08:00或+00:00时区。") from exc
    if timestamp.tzinfo is None:
        return timestamp.replace(tzinfo=timezone.utc)
    try:
        return timestamp.astimezone(timezone.utc)
    except OverflowError as exc:
        raise ApplicationError("时间筛选换算为 UTC 后超出可表示范围，请调整日期或时区。") from exc


class ReportService(TicketWorkflow):
    """An organizer's access derives from current grants, not a user-selected activity field."""

    @staticmethod
    def scope(connection, actor) -> list[str]:
        """Scope."""
        if actor.can_access(Role.ADMINISTRATOR):
            return list(connection.execute(select(EVENTS.c.id)).scalars())
        ids = [str(grant.event_id) for grant in actor.grants if grant.role == Role.ORGANIZER]
        if not ids:
            raise AccessDenied("名单、导出和统计仅限活动组织者或管理员。")
        return ids

    def roster(
        self,
        token: str,
        filters: dict | None = None,
        *,
        include_sensitive=False,
        purpose: str = "",
        exporting: bool = False,
    ) -> list[dict]:
        """Roster."""
        filters = filters or {}
        with self.database.transaction() as connection:
            actor = self.auth.actor(connection, token)
            allowed = self.scope(connection, actor)
            if filters.get("event_id") and parse_uuid(filters["event_id"]) not in allowed:
                raise AccessDenied("筛选的活动不在当前授权范围。")
            if filters.get("session_id"):
                parent = connection.execute(
                    select(SESSIONS.c.event_id).where(
                        SESSIONS.c.id == parse_uuid(filters["session_id"])
                    )
                ).scalar_one_or_none()
                if parent not in allowed:
                    raise AccessDenied("筛选的场次不在当前授权范围。")
            if filters.get("ticket_type_id"):
                parent = connection.execute(
                    select(SESSIONS.c.event_id)
                    .join(TICKET_TYPES, TICKET_TYPES.c.session_id == SESSIONS.c.id)
                    .where(TICKET_TYPES.c.id == parse_uuid(filters["ticket_type_id"]))
                ).scalar_one_or_none()
                if parent not in allowed:
                    raise AccessDenied("筛选的票种不在当前授权范围。")
            if (
                filters.get("from")
                and filters.get("to")
                and parse_time(filters["from"]) > parse_time(filters["to"])
            ):
                raise ApplicationError("报名时间的开始不能晚于结束。")
            if include_sensitive and (
                not actor.can_access(Role.ADMINISTRATOR) or not purpose.strip()
            ):
                raise AccessDenied("完整敏感资料仅管理员可处理，并须填写具体用途。")
            statement = (
                select(
                    TICKETS,
                    ORDERS.c.buyer_user_id,
                    USERS.c.username,
                    IDENTITIES.c.display_name,
                    IDENTITIES.c.encrypted_id,
                    IDENTITIES.c.encrypted_phone,
                    EVENTS.c.name.label("event_name"),
                    SESSIONS.c.starts_at,
                    SESSIONS.c.venue,
                    TICKET_TYPES.c.name.label("type_name"),
                )
                .join(ORDERS, ORDERS.c.id == TICKETS.c.order_id)
                .join(USERS, USERS.c.id == ORDERS.c.buyer_user_id)
                .join(IDENTITIES, IDENTITIES.c.identity_key == TICKETS.c.identity_key)
                .join(SESSIONS, SESSIONS.c.id == TICKETS.c.session_id)
                .join(EVENTS, EVENTS.c.id == SESSIONS.c.event_id)
                .join(TICKET_TYPES, TICKET_TYPES.c.id == TICKETS.c.ticket_type_id)
                .where(EVENTS.c.id.in_(allowed))
            )
            for field, column in (
                ("event_id", EVENTS.c.id),
                ("session_id", TICKETS.c.session_id),
                ("ticket_type_id", TICKETS.c.ticket_type_id),
            ):
                if filters.get(field):
                    statement = statement.where(column == parse_uuid(filters[field]))
            if filters.get("state"):
                statement = statement.where(TICKETS.c.state == TicketState(filters["state"]))
            if filters.get("from"):
                statement = statement.where(TICKETS.c.created_at >= parse_time(filters["from"]))
            if filters.get("to"):
                statement = statement.where(TICKETS.c.created_at <= parse_time(filters["to"]))
            rows = (
                connection.execute(statement.order_by(TICKETS.c.created_at, TICKETS.c.id))
                .mappings()
                .all()
            )
            ids = [row["id"] for row in rows]
            checked = {}
            for record in connection.execute(
                select(CHECKINS)
                .where(CHECKINS.c.ticket_id.in_(ids))
                .order_by(CHECKINS.c.occurred_at)
            ):
                checked.setdefault(record.ticket_id, record.occurred_at)
            order_ids = {row["order_id"] for row in rows}
            paid = {
                row.order_id: row.paid_at
                for row in connection.execute(
                    select(PAYMENTS).where(
                        PAYMENTS.c.order_id.in_(order_ids),
                        PAYMENTS.c.state == PaymentState.SUCCEEDED,
                    )
                )
            }
            result = []
            for row in rows:
                document, phone = self.store.privacy.decrypt(
                    row["encrypted_id"]
                ), self.store.privacy.decrypt(row["encrypted_phone"])
                result.append(
                    {
                        "order_id": row["order_id"],
                        "ticket_id": row["id"],
                        "buyer": row["username"],
                        "spectator": row["display_name"],
                        "phone": phone if include_sensitive else phone[:3] + "****" + phone[-4:],
                        "document": (
                            document
                            if include_sensitive
                            else document[:3] + "********" + document[-4:]
                        ),
                        "event": row["event_name"],
                        "session_id": row["session_id"],
                        "starts_at": row["starts_at"],
                        "venue": row["venue"],
                        "ticket_type": row["type_name"],
                        "price": row["paid_price"],
                        "state": row["state"],
                        "registered_at": row["created_at"],
                        "paid_at": paid.get(row["order_id"]),
                        "checked_at": checked.get(row["id"]),
                    }
                )
            if exporting or include_sensitive:
                write_audit(
                    connection,
                    actor,
                    "roster.exported" if exporting else "roster.sensitive_read",
                    filters.get("event_id") or str(uuid4()),
                    object_type="roster",
                    reason=purpose,
                    details={
                        "rows": len(result),
                        "sensitive": include_sensitive,
                        "filters": filters,
                    },
                )
            return result

    def export(self, token: str, filters=None, *, include_sensitive=False, purpose="") -> bytes:
        """Export."""
        return csv_bytes(
            self.roster(
                token, filters, include_sensitive=include_sensitive, purpose=purpose, exporting=True
            )
        )

    def statistics(self, token: str, event_id: str = "") -> list[dict]:
        """Statistics."""
        with self.database.transaction() as connection:
            actor = self.auth.actor(connection, token)
            allowed = self.scope(connection, actor)
            if event_id:
                if parse_uuid(event_id) not in allowed:
                    raise AccessDenied("不能统计未授权活动。")
                allowed = [parse_uuid(event_id)]
            sessions = connection.execute(
                select(SESSIONS, EVENTS.c.status.label("event_status"))
                .join(EVENTS, EVENTS.c.id == SESSIONS.c.event_id)
                .where(SESSIONS.c.event_id.in_(allowed))
            ).all()
            ids = [row.id for row in sessions]
            types = connection.execute(
                select(TICKET_TYPES).where(TICKET_TYPES.c.session_id.in_(ids))
            ).all()
            tickets = connection.execute(select(TICKETS).where(TICKETS.c.session_id.in_(ids))).all()
            ticket_ids = [row.id for row in tickets]
            claims = set(
                connection.execute(
                    select(ACTIVE_CLAIMS.c.ticket_id).where(ACTIVE_CLAIMS.c.session_id.in_(ids))
                ).scalars()
            )
            checked = set(
                connection.execute(
                    select(CHECKINS.c.ticket_id).where(CHECKINS.c.ticket_id.in_(ticket_ids))
                ).scalars()
            )
            absent = set(
                connection.execute(
                    select(ABSENCES.c.ticket_id).where(ABSENCES.c.ticket_id.in_(ticket_ids))
                ).scalars()
            )
            waiting = Counter(
                connection.execute(
                    select(WAIT_ENTRIES.c.ticket_type_id).where(
                        WAIT_ENTRIES.c.session_id.in_(ids), WAIT_ENTRIES.c.state == "waiting"
                    )
                ).scalars()
            )
            reminders = Counter(
                connection.execute(
                    select(REMINDERS.c.event_id).where(
                        REMINDERS.c.event_id.in_(allowed), REMINDERS.c.active.is_(True)
                    )
                ).scalars()
            )
            inventory = InventoryView.load(connection, ids)
        lookup = {row.id: row for row in sessions}
        result = []
        for item in types:
            session = lookup[item.session_id]
            children = [row for row in tickets if row.ticket_type_id == item.id]
            counts = Counter(row.state for row in children)
            occupied = sum(row.id in claims for row in children)
            unallocated = max(0, item.capacity - occupied)
            sellable = (
                session.event_status == EventStatus.PUBLISHED
                and item.enabled
                and session.sales_status in {SalesStatus.SCHEDULED, SalesStatus.OPEN}
                and session.sales_opens_at <= self.store.now() < session.sales_closes_at
            )
            result.append(
                {
                    "id": item.id,
                    "event_id": session.event_id,
                    "session_id": session.id,
                    "ticket_type": item.name,
                    "capacity": item.capacity,
                    "registered": sum(
                        counts[state]
                        for state in (
                            TicketState.REGISTERED,
                            TicketState.CHECKED_IN,
                            TicketState.ABSENT,
                        )
                    ),
                    "pending": counts[TicketState.PENDING_PAYMENT],
                    "refunding": counts[TicketState.REFUNDING],
                    "occupied": occupied,
                    "unallocated": unallocated,
                    "sellable": (
                        inventory.type_room(
                            {"id": session.id, "capacity": session.capacity},
                            next(
                                row for row in inventory.types[session.id] if row["id"] == item.id
                            ),
                        )
                        if sellable
                        else 0
                    ),
                    "waitlist": waiting[item.id],
                    "checked": counts[TicketState.CHECKED_IN],
                    "absent": counts[TicketState.ABSENT],
                    "cancelled": counts[TicketState.CANCELLED],
                    "refunded": counts[TicketState.REFUNDED],
                    "invalidated": counts[TicketState.INVALIDATED],
                    "historically_checked": sum(row.id in checked for row in children),
                    "historically_absent": sum(row.id in absent for row in children),
                    "reminder_subscriptions": reminders[session.event_id],
                }
            )
        counts = (
            "registered",
            "pending",
            "refunding",
            "occupied",
            "waitlist",
            "checked",
            "absent",
            "cancelled",
            "refunded",
            "invalidated",
            "historically_checked",
            "historically_absent",
        )
        session_summaries = []
        for current in sessions:
            children = [row for row in result if row["session_id"] == current.id]
            summary = {key: sum(row[key] for row in children) for key in counts}
            summary.update(
                id="session:" + current.id,
                event_id=current.event_id,
                session_id=current.id,
                ticket_type="场次汇总",
                capacity=current.capacity,
                reminder_subscriptions=reminders[current.event_id],
            )
            summary["unallocated"] = max(0, current.capacity - summary["occupied"])
            selling = (
                current.event_status == EventStatus.PUBLISHED
                and current.sales_status in {SalesStatus.OPEN, SalesStatus.SCHEDULED}
                and current.sales_opens_at <= self.store.now() < current.sales_closes_at
            )
            summary["sellable"] = (
                inventory.session_room({"id": current.id, "capacity": current.capacity})
                if selling
                else 0
            )
            session_summaries.append(summary)
        for event in allowed:
            children = [row for row in session_summaries if row["event_id"] == event]
            if children:
                summary = {
                    key: sum(row[key] for row in children)
                    for key in (*counts, "capacity", "unallocated", "sellable")
                }
                summary.update(
                    id="event:" + event,
                    event_id=event,
                    session_id="",
                    ticket_type="活动汇总",
                    reminder_subscriptions=reminders[event],
                )
                result.append(summary)
        return result + session_summaries

    def reviews(self, token: str) -> dict:
        """Reviews."""
        with self.database.transaction() as connection:
            actor = self.auth.actor(connection, token)
            allowed = self.scope(connection, actor)
            corrections = connection.execute(
                select(CORRECTIONS)
                .join(TICKETS, TICKETS.c.id == CORRECTIONS.c.ticket_id)
                .join(SESSIONS, SESSIONS.c.id == TICKETS.c.session_id)
                .where(SESSIONS.c.event_id.in_(allowed))
            )
            offline = []
            if actor.can_access(Role.ADMINISTRATOR):
                offline = [
                    dict(row)
                    for row in connection.execute(
                        select(OFFLINE_EVENTS).where(
                            OFFLINE_EVENTS.c.state.in_(["anomaly", "reviewed"])
                        )
                    ).mappings()
                ]
            return {
                "corrections": [dict(row) for row in corrections.mappings()],
                "offline": offline,
            }

    def logs(self, token: str, filters: dict | None = None) -> list[dict]:
        """Logs."""
        filters = filters or {}
        with self.database.transaction() as connection:
            self.auth.require_admin(connection, token)
            statement = select(AUDIT_LOGS)
            for key in ("actor_user_id", "actor_role", "object_id", "object_type", "result"):
                if filters.get(key):
                    statement = statement.where(AUDIT_LOGS.c[key] == filters[key])
            if filters.get("action"):
                statement = statement.where(
                    AUDIT_LOGS.c.action.contains(filters["action"], autoescape=True)
                )
            if filters.get("from"):
                statement = statement.where(AUDIT_LOGS.c.created_at >= parse_time(filters["from"]))
            if filters.get("to"):
                statement = statement.where(AUDIT_LOGS.c.created_at <= parse_time(filters["to"]))
            return [
                dict(row)
                for row in connection.execute(
                    statement.order_by(AUDIT_LOGS.c.created_at.desc(), AUDIT_LOGS.c.id)
                ).mappings()
            ]

    def archive_logs(self, token: str, filters: dict | None = None) -> bytes:
        """Archive logs."""
        rows = self.logs(token, filters)
        with self.database.transaction() as connection:
            actor = self.auth.require_admin(connection, token)
            write_audit(
                connection,
                actor,
                "audit.archived",
                str(uuid4()),
                object_type="audit",
                details={"rows": len(rows), "filters": filters or {}},
            )
        return json.dumps(rows, ensure_ascii=False, indent=2, default=str).encode("utf-8")
