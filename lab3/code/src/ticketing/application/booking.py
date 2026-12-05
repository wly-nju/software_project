"""Atomic 1–4-ticket booking, durable idempotency and buyer-only order/credential views."""

from collections import Counter
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from hashlib import sha256
import json
from uuid import UUID, uuid4

from sqlalchemy import select

from ticketing.application.context import AccessDenied, ApplicationError, parse_uuid, write_audit
from ticketing.application.ticket_store import TicketStore
from ticketing.domain.access import Role
from ticketing.domain.catalog import EventStatus, SalesStatus
from ticketing.domain.common import StateConflict, require_amount
from ticketing.domain.orders import Order, OrderState, Ticket, TicketState
from ticketing.infrastructure.privacy import credential_digest
from ticketing.infrastructure.tables import (
    ACTIVE_CLAIMS,
    CREDENTIALS,
    EVENTS,
    IDENTITIES,
    NOTIFICATIONS,
    ORDERS,
    PAYMENTS,
    REFUNDS,
    SESSION_SEATS,
    SESSION_ZONES,
    SESSIONS,
    TICKETS,
    TICKET_TYPES,
    USER_SPECTATORS,
)
from ticketing.infrastructure.tables.workflows import WAIT_ENTRIES


@dataclass(frozen=True)
class BookingItem:
    """A selected spectator/type/seat and the price the user actually confirmed."""

    identity_key: str
    ticket_type_id: str
    expected_price: Decimal
    seat_id: str | None = None


@dataclass(frozen=True)
class BookingRequest:
    """The UI keeps request_id unchanged while retrying an uncertain submission."""

    request_id: str
    session_id: str
    items: tuple[BookingItem, ...]

    def digest(self) -> str:
        """Normalize insignificant item order and decimal formatting before hashing."""
        if not 1 <= len(self.items) <= 4:
            raise ApplicationError("一次下单必须包含1～4张子票。")
        payload = []
        for item in self.items:
            require_amount(item.expected_price)
            payload.append(
                {
                    "identity": item.identity_key,
                    "type": parse_uuid(item.ticket_type_id),
                    "price": format(item.expected_price.normalize(), "f"),
                    "seat": parse_uuid(item.seat_id) if item.seat_id else None,
                }
            )
        payload.sort(key=lambda item: (item["identity"], item["type"], item["seat"] or ""))
        document = {"session": parse_uuid(self.session_id), "items": payload}
        encoded = json.dumps(document, sort_keys=True, separators=(",", ":")).encode()
        return sha256(encoded).hexdigest()


@dataclass(frozen=True)
class AllocationContext:
    """The locked read set shared by pure allocation checks and atomic persistence."""

    session: object
    types: dict
    identities: dict
    claims: list
    actor: object
    event: object
    digest: str


class BookingService:
    """A session lock and current reads protect capacity even under MySQL repeatable read."""

    def __init__(self, store: TicketStore) -> None:
        """Init."""
        self.store = store
        self.auth, self.database = store.auth, store.database

    @staticmethod
    def assert_sale(event, session, now) -> None:
        """Assert sale."""
        if event.status != EventStatus.PUBLISHED or session.sales_status not in {
            SalesStatus.SCHEDULED,
            SalesStatus.OPEN,
        }:
            raise StateConflict("活动暂停、未发布或场次不可售，请刷新后重试。")
        if not session.sales_opens_at <= now < session.sales_closes_at:
            raise StateConflict("当前不在报名时段内，截止后不接受新下单。")

    def create_order(self, token: str, request: BookingRequest) -> str:
        """Invalid items roll back the order, claims, credentials, audit and notice."""
        received_at = self.store.now()
        request = BookingRequest(
            parse_uuid(request.request_id),
            parse_uuid(request.session_id),
            tuple(
                BookingItem(
                    item.identity_key,
                    parse_uuid(item.ticket_type_id),
                    item.expected_price,
                    parse_uuid(item.seat_id) if item.seat_id else None,
                )
                for item in request.items
            ),
        )
        digest = request.digest()
        with self.database.request_transaction(request.request_id) as connection:
            actor = self.store.participant(connection, token)
            previous = connection.execute(
                select(ORDERS).where(ORDERS.c.request_id == request.request_id)
            ).first()
            if previous:
                if previous.buyer_user_id != str(actor.id) or previous.payload_digest != digest:
                    raise AccessDenied("该请求号已绑定其他账号或不同内容，不能重复使用。")
                return previous.id
            hint = connection.execute(
                select(SESSIONS.c.event_id).where(SESSIONS.c.id == request.session_id)
            ).first()
            if hint is None:
                raise ApplicationError("场次不存在。")
            # Shared activity state precedes the session lock, matching catalog lock order.
            event = connection.execute(
                select(EVENTS).where(EVENTS.c.id == hint.event_id).with_for_update(read=True)
            ).one()
            session = self.store.lock_session(connection, request.session_id)
            now = self.store.now()
            self.assert_sale(event, session, received_at)
            self.store.expire_session(connection, session.id, now)
            self.store.rebalance(connection, session.id)
            types = {
                row.id: row
                for row in connection.execute(
                    select(TICKET_TYPES)
                    .where(TICKET_TYPES.c.session_id == session.id)
                    .order_by(TICKET_TYPES.c.id)
                    .with_for_update()
                ).all()
            }
            context = AllocationContext(
                session,
                types,
                {
                    row.identity_key: row
                    for row in connection.execute(
                        select(IDENTITIES)
                        .join(
                            USER_SPECTATORS,
                            USER_SPECTATORS.c.identity_key == IDENTITIES.c.identity_key,
                        )
                        .where(
                            USER_SPECTATORS.c.user_id == str(actor.id),
                            IDENTITIES.c.identity_key.in_(
                                [item.identity_key for item in request.items]
                            ),
                        )
                        .order_by(IDENTITIES.c.identity_key)
                        .with_for_update(read=True)
                    )
                },
                self.store.current_claims(connection, session.id),
                actor,
                event,
                digest,
            )
            tickets = self.validate_items(connection, request, context)
            return self.persist_order(connection, request, context, tickets, now)

    def persist_order(self, connection, request, context, tickets, now) -> str:
        """Persist an already-validated aggregate and its same-transaction effects."""
        total = sum((ticket.paid_price for ticket in tickets), Decimal("0"))
        require_amount(total)
        order_id = str(tickets[0].order_id)
        deadline = now + timedelta(minutes=15) if total > 0 else None
        Order(
            UUID(order_id),
            UUID(request.request_id),
            context.actor.id,
            UUID(request.session_id),
            context.digest,
            tuple(tickets),
            deadline,
        )
        connection.execute(
            ORDERS.insert().values(
                id=order_id,
                request_id=request.request_id,
                payload_digest=context.digest,
                buyer_user_id=str(context.actor.id),
                session_id=request.session_id,
                state=OrderState.PENDING_PAYMENT if total else OrderState.CONFIRMED,
                total_amount=total,
                pay_deadline=deadline,
                created_at=now,
            )
        )
        for ticket in tickets:
            ticket_type = context.types[str(ticket.ticket_type_id)]
            snapshot = {
                "event_name": context.event.name,
                "ticket_type_name": ticket_type.name,
                "city": context.session.city,
                "venue": context.session.venue,
                "starts_at": context.session.starts_at.isoformat(),
                "rules": ticket_type.rules,
                "price": str(ticket.paid_price),
            }
            if ticket.seat_id:
                snapshot["seat_label"] = connection.execute(
                    select(SESSION_SEATS.c.label).where(SESSION_SEATS.c.id == str(ticket.seat_id))
                ).scalar_one()
            connection.execute(
                TICKETS.insert().values(
                    id=str(ticket.id),
                    order_id=order_id,
                    session_id=request.session_id,
                    ticket_type_id=str(ticket.ticket_type_id),
                    identity_key=ticket.identity_key,
                    holder_user_id=str(context.actor.id),
                    seat_id=str(ticket.seat_id) if ticket.seat_id else None,
                    paid_price=ticket.paid_price,
                    rule_snapshot=snapshot,
                    state=ticket.state,
                    created_at=now,
                    updated_at=now,
                )
            )
            connection.execute(
                ACTIVE_CLAIMS.insert().values(
                    ticket_id=str(ticket.id),
                    session_id=request.session_id,
                    identity_key=ticket.identity_key,
                    seat_id=str(ticket.seat_id) if ticket.seat_id else None,
                )
            )
            if ticket.state == TicketState.REGISTERED:
                self.store.issue_credential(connection, str(ticket.id))
            connection.execute(
                WAIT_ENTRIES.update()
                .where(
                    WAIT_ENTRIES.c.session_id == request.session_id,
                    WAIT_ENTRIES.c.identity_key == ticket.identity_key,
                    WAIT_ENTRIES.c.state == "waiting",
                )
                .values(state="superseded")
            )
        write_audit(
            connection,
            context.actor,
            "order.created",
            order_id,
            object_type="order",
            details={"tickets": len(tickets), "total_amount": str(total)},
        )
        self.store.notice(
            connection,
            str(context.actor.id),
            order_id,
            "订单已创建",
            "免费票已报名；收费票须在原15分钟期限内完成模拟支付。",
        )
        return order_id

    @staticmethod
    def validate_items(connection, request, context):
        """Check all proposed items before creating a single child row."""
        by_type = Counter(row.ticket_type_id for row in context.claims)
        by_zone = Counter(row.zone_id for row in context.claims if row.zone_id)
        occupied_ids = {row.identity_key for row in context.claims}
        occupied_seats = {row.seat_id for row in context.claims if row.seat_id}
        zones = {
            row.id: row
            for row in connection.execute(
                select(SESSION_ZONES)
                .where(SESSION_ZONES.c.session_id == context.session.id)
                .with_for_update()
            ).all()
        }
        seats = {
            row.id: row
            for row in connection.execute(
                select(SESSION_SEATS)
                .where(SESSION_SEATS.c.session_id == context.session.id)
                .with_for_update()
            ).all()
        }
        order_id, result = uuid4(), []
        for item in request.items:
            ticket_type = context.types.get(item.ticket_type_id)
            if item.identity_key not in context.identities:
                raise AccessDenied("观演人未关联当前账号，不能使用其他账号的资料直接下单。")
            if ticket_type is None or not ticket_type.enabled:
                raise ApplicationError("票种不存在、跨场次或已停售。")
            if ticket_type.price != item.expected_price:
                raise StateConflict("票价已变化，请刷新并重新确认价格。")
            if item.identity_key in occupied_ids:
                raise StateConflict("该观演人在本场次已有有效票或占位，整单未创建。")
            if (
                len(context.claims) + len(result) >= context.session.capacity
                or by_type[ticket_type.id] >= ticket_type.capacity
            ):
                raise StateConflict("名额不足，整单未创建。候补将在后续批次接入。")
            if (
                ticket_type.zone_id
                and by_zone[ticket_type.zone_id] >= zones[ticket_type.zone_id].capacity
            ):
                raise StateConflict("区域容量已满，整单未创建。")
            seat = seats.get(item.seat_id) if item.seat_id else None
            if ticket_type.rules.get("seat_required"):
                if seat is None or seat.zone_id != ticket_type.zone_id:
                    raise ApplicationError("选座票必须选择该票种同区域的座位。")
            elif item.seat_id:
                raise ApplicationError("该票种无需选座，请勿提交座位。")
            if item.seat_id and item.seat_id in occupied_seats:
                raise StateConflict("该座位已占用，整单未创建。")
            state = TicketState.PENDING_PAYMENT if ticket_type.price > 0 else TicketState.REGISTERED
            result.append(
                Ticket(
                    uuid4(),
                    order_id,
                    UUID(context.session.id),
                    UUID(ticket_type.id),
                    item.identity_key,
                    context.actor.id,
                    ticket_type.price,
                    state,
                    UUID(item.seat_id) if item.seat_id else None,
                )
            )
            by_type[ticket_type.id] += 1
            by_zone[ticket_type.zone_id] += 1
            occupied_ids.add(item.identity_key)
            if item.seat_id:
                occupied_seats.add(item.seat_id)
        return result

    def session_detail(self, token: str, session_id: str) -> dict:
        """A displayed availability is advisory; create_order always checks current rows."""
        with self.database.transaction() as connection:
            self.store.participant(connection, token)
            session = connection.execute(
                select(SESSIONS).where(SESSIONS.c.id == parse_uuid(session_id))
            ).first()
            if session is None:
                raise ApplicationError("场次不存在。")
            event = connection.execute(select(EVENTS).where(EVENTS.c.id == session.event_id)).one()
            if event.status != EventStatus.PUBLISHED:
                raise StateConflict("活动尚未公开或已下架。")
            claims = connection.execute(
                select(ACTIVE_CLAIMS.c.seat_id, TICKETS.c.ticket_type_id, TICKET_TYPES.c.zone_id)
                .join(TICKETS, TICKETS.c.id == ACTIVE_CLAIMS.c.ticket_id)
                .join(TICKET_TYPES, TICKET_TYPES.c.id == TICKETS.c.ticket_type_id)
                .where(ACTIVE_CLAIMS.c.session_id == session.id)
            ).all()
            types = connection.execute(
                select(TICKET_TYPES).where(
                    TICKET_TYPES.c.session_id == session.id, TICKET_TYPES.c.enabled.is_(True)
                )
            ).all()
            zones = {
                row.id: row
                for row in connection.execute(
                    select(SESSION_ZONES).where(SESSION_ZONES.c.session_id == session.id)
                ).all()
            }
            seats = (
                connection.execute(
                    select(SESSION_SEATS).where(SESSION_SEATS.c.session_id == session.id)
                )
                .mappings()
                .all()
            )
            occupied = {row.seat_id for row in claims if row.seat_id}
            result = []
            for item in types:
                available = min(
                    session.capacity - len(claims),
                    item.capacity - sum(row.ticket_type_id == item.id for row in claims),
                )
                if item.zone_id:
                    available = min(
                        available,
                        zones[item.zone_id].capacity
                        - sum(row.zone_id == item.zone_id for row in claims),
                    )
                if item.rules.get("seat_required"):
                    available = min(
                        available,
                        sum(
                            row["zone_id"] == item.zone_id and row["id"] not in occupied
                            for row in seats
                        ),
                    )
                result.append(
                    {
                        "id": item.id,
                        "name": item.name,
                        "price": item.price,
                        "zone_id": item.zone_id,
                        "seat_required": bool(item.rules.get("seat_required")),
                        "available": max(0, available),
                    }
                )
            return {
                "id": session.id,
                "event_name": event.name,
                "starts_at": session.starts_at,
                "sales_closes_at": session.sales_closes_at,
                "types": result,
                "seats": [{**row, "available": row["id"] not in occupied} for row in seats],
            }

    def list_orders(self, token: str) -> list[dict]:
        """Return only the original buyer's orders, without disclosing other users' IDs."""
        with self.database.transaction() as connection:
            actor = self.auth.actor(connection, token)
            rows = (
                connection.execute(
                    select(ORDERS, EVENTS.c.name.label("event_name"))
                    .join(SESSIONS, SESSIONS.c.id == ORDERS.c.session_id)
                    .join(EVENTS, EVENTS.c.id == SESSIONS.c.event_id)
                    .where(ORDERS.c.buyer_user_id == str(actor.id))
                    .order_by(ORDERS.c.created_at.desc())
                    .limit(200)
                )
                .mappings()
                .all()
            )
            return [dict(row) for row in rows]

    def order_detail(self, token: str, order_id: str) -> dict:
        """Only the current holder receives a raw credential; administrators see metadata."""
        order_id = parse_uuid(order_id)
        with self.database.transaction() as connection:
            actor = self.auth.actor(connection, token)
            order = (
                connection.execute(select(ORDERS).where(ORDERS.c.id == parse_uuid(order_id)))
                .mappings()
                .first()
            )
            if order is None or (
                order["buyer_user_id"] != str(actor.id) and not actor.can_access(Role.ADMINISTRATOR)
            ):
                raise AccessDenied("没有该订单的查看权限。")
            result = dict(order)
            result["tickets"] = []
            for ticket in self.store.tickets(connection, order_id):
                identity = connection.execute(
                    select(IDENTITIES.c.display_name).where(
                        IDENTITIES.c.identity_key == ticket.identity_key
                    )
                ).scalar_one()
                raw = ""
                current = connection.execute(
                    select(CREDENTIALS).where(
                        CREDENTIALS.c.ticket_id == ticket.id, CREDENTIALS.c.revoked_at.is_(None)
                    )
                ).first()
                if current and ticket.holder_user_id == str(actor.id):
                    raw = self.store.privacy.credential(ticket.id, current.id)
                    if credential_digest(raw) != current.token_digest:
                        raise ApplicationError("当前凭证与原密钥不匹配，拒绝生成替代凭证。")
                result["tickets"].append(
                    {
                        "id": ticket.id,
                        "name": identity,
                        "ticket_type_name": ticket.rule_snapshot.get("ticket_type_name", ""),
                        "state": ticket.state,
                        "price": ticket.paid_price,
                        "seat_id": ticket.seat_id,
                        "seat_label": ticket.rule_snapshot.get("seat_label", "无需选座"),
                        "credential": raw,
                    }
                )
            result["payments"] = [
                dict(row)
                for row in connection.execute(
                    select(PAYMENTS).where(PAYMENTS.c.order_id == order_id)
                ).mappings()
            ]
            result["refunds"] = [
                dict(row)
                for row in connection.execute(
                    select(REFUNDS)
                    .join(PAYMENTS, PAYMENTS.c.id == REFUNDS.c.payment_id)
                    .where(PAYMENTS.c.order_id == order_id)
                ).mappings()
            ]
            return result

    def messages(self, token: str) -> list[dict]:
        """Order notices are private to their recipient, including after a GUI identity switch."""
        with self.database.transaction() as connection:
            actor = self.auth.actor(connection, token)
            return [
                dict(row)
                for row in connection.execute(
                    select(NOTIFICATIONS)
                    .where(NOTIFICATIONS.c.recipient_user_id == str(actor.id))
                    .order_by(NOTIFICATIONS.c.created_at.desc())
                    .limit(200)
                ).mappings()
            ]

    def held_tickets(self, token: str) -> list[dict]:
        """A transferee sees their own child ticket, never the buyer's other tickets or finances."""
        with self.database.transaction() as connection:
            actor = self.auth.actor(connection, token)
            rows = (
                connection.execute(
                    select(
                        TICKETS,
                        EVENTS.c.name.label("event_name"),
                        SESSIONS.c.starts_at,
                        TICKET_TYPES.c.name.label("ticket_type_name"),
                    )
                    .join(SESSIONS, SESSIONS.c.id == TICKETS.c.session_id)
                    .join(EVENTS, EVENTS.c.id == SESSIONS.c.event_id)
                    .join(TICKET_TYPES, TICKET_TYPES.c.id == TICKETS.c.ticket_type_id)
                    .where(TICKETS.c.holder_user_id == str(actor.id))
                    .order_by(TICKETS.c.created_at.desc())
                )
                .mappings()
                .all()
            )
            result = []
            for row in rows:
                current = connection.execute(
                    select(CREDENTIALS).where(
                        CREDENTIALS.c.ticket_id == row["id"], CREDENTIALS.c.revoked_at.is_(None)
                    )
                ).first()
                credential = self.store.privacy.credential(row["id"], current.id) if current else ""
                if current and credential_digest(credential) != current.token_digest:
                    raise ApplicationError("凭证密钥不匹配，拒绝生成替代凭证。")
                name = connection.execute(
                    select(IDENTITIES.c.display_name).where(
                        IDENTITIES.c.identity_key == row["identity_key"]
                    )
                ).scalar_one()
                result.append(
                    {
                        "id": row["id"],
                        "order_id": row["order_id"],
                        "session_id": row["session_id"],
                        "event_name": row["event_name"],
                        "ticket_type_name": row["ticket_type_name"],
                        "name": name,
                        "state": row["state"],
                        "price": row["paid_price"],
                        "starts_at": row["starts_at"],
                        "transfer_locked": row["transfer_locked"],
                        "seat_label": row["rule_snapshot"].get("seat_label", "无需选座"),
                        "credential": credential,
                    }
                )
            return result
