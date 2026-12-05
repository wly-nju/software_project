"""Persistent first-in queue, atomic priority promotion and cross-type deduplication."""

from decimal import Decimal
from uuid import UUID, uuid4

from sqlalchemy import select

from ticketing.application.booking import (
    AllocationContext,
    BookingItem,
    BookingRequest,
    BookingService,
)
from ticketing.application.context import AccessDenied, ApplicationError, parse_uuid, write_audit
from ticketing.application.context import system_job
from ticketing.application.workflow import TicketWorkflow
from ticketing.domain.access import User
from ticketing.domain.catalog import EventStatus, SalesStatus
from ticketing.domain.common import StateConflict
from ticketing.infrastructure.tables import (
    ACTIVE_CLAIMS,
    EVENTS,
    IDENTITIES,
    SESSION_SEATS,
    SESSION_ZONES,
    TICKET_TYPES,
    USERS,
    USER_SPECTATORS,
)
from ticketing.infrastructure.tables.workflows import WAIT_ENTRIES


class WaitlistService(TicketWorkflow):
    """All queue writes share the session allocation mutex with direct purchases."""

    def __init__(self, store):
        """Init."""
        super().__init__(store)
        store.allocation_handler = self.promote_locked

    def join_many(
        self, token: str, session_id: str, type_id: str, identities: list[str]
    ) -> list[dict]:
        """Each person has an independent result; the four-ticket purchase limit does not apply."""
        with self.database.transaction() as connection:
            self.store.participant(connection, token)
        if not identities:
            raise ApplicationError("请至少选择一位观演人。")
        results = []
        for key in dict.fromkeys(identities):
            try:
                identifier = self.join(token, session_id, type_id, key)
                results.append(
                    {
                        "identity_key": key,
                        "entry_id": identifier,
                        "success": True,
                        "message": "候补已受理或恢复原顺位",
                    }
                )
            except (ApplicationError, StateConflict) as exc:
                results.append(
                    {"identity_key": key, "entry_id": None, "success": False, "message": str(exc)}
                )
        return results

    def join(self, token: str, session_id: str, type_id: str, identity_key: str) -> str:
        """Queue only when the requested type is sold out; queue entries never claim stock."""
        session_id, type_id = parse_uuid(session_id), parse_uuid(type_id)
        with self.database.transaction() as connection:
            actor = self.store.participant(connection, token)
            session = self.store.lock_session(connection, session_id)
            now = self.store.now()
            event = connection.execute(select(EVENTS).where(EVENTS.c.id == session.event_id)).one()
            BookingService.assert_sale(event, session, now)
            if not session.waitlist_enabled:
                raise StateConflict("本场次未开启候补。")
            link = connection.execute(
                select(USER_SPECTATORS).where(
                    USER_SPECTATORS.c.user_id == str(actor.id),
                    USER_SPECTATORS.c.identity_key == identity_key,
                )
            ).first()
            if not link:
                raise AccessDenied("只能为已关联当前账号的观演人候补。")
            self.store.expire_session(connection, session.id, now)
            self.promote_locked(connection, session.id)
            if connection.execute(
                select(ACTIVE_CLAIMS.c.ticket_id).where(
                    ACTIVE_CLAIMS.c.session_id == session.id,
                    ACTIVE_CLAIMS.c.identity_key == identity_key,
                )
            ).first():
                raise StateConflict("该观演人已有同场次有效票或待支付占位。")
            previous = connection.execute(
                select(WAIT_ENTRIES)
                .where(
                    WAIT_ENTRIES.c.session_id == session.id,
                    WAIT_ENTRIES.c.ticket_type_id == type_id,
                    WAIT_ENTRIES.c.identity_key == identity_key,
                    WAIT_ENTRIES.c.state == "waiting",
                )
                .with_for_update()
            ).first()
            if previous:
                if previous.user_id != str(actor.id):
                    raise StateConflict("该身份已通过其他账号在同一票种候补，不能重复入队。")
                return previous.id
            item = connection.execute(
                select(TICKET_TYPES)
                .where(
                    TICKET_TYPES.c.id == type_id,
                    TICKET_TYPES.c.session_id == session.id,
                    TICKET_TYPES.c.enabled.is_(True),
                )
                .with_for_update()
            ).first()
            if item is None:
                raise StateConflict("票种已停售或不属于该场次。")
            claims = self.store.current_claims(connection, session.id)
            available = min(
                session.capacity - len(claims),
                item.capacity - sum(row.ticket_type_id == type_id for row in claims),
            )
            if item.zone_id:
                capacity = connection.execute(
                    select(SESSION_ZONES.c.capacity).where(SESSION_ZONES.c.id == item.zone_id)
                ).scalar_one()
                available = min(
                    available, capacity - sum(row.zone_id == item.zone_id for row in claims)
                )
            if item.rules.get("seat_required"):
                occupied = {row.seat_id for row in claims}
                seats = (
                    connection.execute(
                        select(SESSION_SEATS.c.id).where(SESSION_SEATS.c.zone_id == item.zone_id)
                    )
                    .scalars()
                    .all()
                )
                available = min(available, sum(seat not in occupied for seat in seats))
            if available > 0:
                raise StateConflict("当前仍有可售名额，请直接报名。")
            entry_id = str(uuid4())
            connection.execute(
                WAIT_ENTRIES.insert().values(
                    id=entry_id,
                    user_id=str(actor.id),
                    identity_key=identity_key,
                    session_id=session.id,
                    ticket_type_id=type_id,
                    state="waiting",
                    created_at=now,
                )
            )
            write_audit(
                connection,
                actor,
                "waitlist.joined",
                entry_id,
                object_type="waitlist",
                details={"session_id": session.id, "ticket_type_id": type_id},
            )
            return entry_id

    def list(self, token: str) -> list[dict]:
        """Stable sequence is the server's committed queue order, never client click time."""
        with self.database.transaction() as connection:
            actor = self.auth.actor(connection, token)
            return [
                dict(row)
                for row in connection.execute(
                    select(
                        WAIT_ENTRIES,
                        IDENTITIES.c.display_name,
                        TICKET_TYPES.c.name.label("type_name"),
                    )
                    .join(IDENTITIES, IDENTITIES.c.identity_key == WAIT_ENTRIES.c.identity_key)
                    .join(TICKET_TYPES, TICKET_TYPES.c.id == WAIT_ENTRIES.c.ticket_type_id)
                    .where(WAIT_ENTRIES.c.user_id == str(actor.id))
                    .order_by(WAIT_ENTRIES.c.sequence)
                ).mappings()
            ]

    def withdraw(self, token: str, entry_id: str) -> None:
        """Leaving is terminal; a promoted paid place is declined through order cancellation."""
        with self.database.transaction() as connection:
            actor = self.auth.actor(connection, token)
            hint = connection.execute(
                select(WAIT_ENTRIES).where(WAIT_ENTRIES.c.id == parse_uuid(entry_id))
            ).first()
            if hint is None or hint.user_id != str(actor.id):
                raise AccessDenied("没有该候补记录的操作权限。")
            self.store.lock_session(connection, hint.session_id)
            entry = connection.execute(
                select(WAIT_ENTRIES).where(WAIT_ENTRIES.c.id == hint.id).with_for_update()
            ).one()
            if entry.state == "withdrawn":
                return
            if entry.state != "waiting":
                raise StateConflict("该候补已结束；递补后的票请在订单中取消或退票。")
            connection.execute(
                WAIT_ENTRIES.update().where(WAIT_ENTRIES.c.id == entry.id).values(state="withdrawn")
            )
            write_audit(connection, actor, "waitlist.withdrawn", entry.id, object_type="waitlist")
            self.promote_locked(connection, entry.session_id)

    @system_job
    def promote_locked(self, connection, session_id: str) -> int:
        """Called before new allocation and after every release, in the same transaction."""
        session = self.store.lock_session(connection, session_id)
        now = self.store.now()
        event = connection.execute(select(EVENTS).where(EVENTS.c.id == session.event_id)).one()
        if session.sales_status == SalesStatus.CANCELLED or now >= session.sales_closes_at:
            entries = connection.execute(
                select(WAIT_ENTRIES)
                .where(WAIT_ENTRIES.c.session_id == session.id, WAIT_ENTRIES.c.state == "waiting")
                .with_for_update()
            ).all()
            for entry in entries:
                connection.execute(
                    WAIT_ENTRIES.update()
                    .where(WAIT_ENTRIES.c.id == entry.id)
                    .values(state="expired")
                )
                write_audit(connection, None, "waitlist.expired", entry.id, object_type="waitlist")
            return 0
        if (
            event.status != EventStatus.PUBLISHED
            or not session.waitlist_enabled
            or session.sales_status not in {SalesStatus.OPEN, SalesStatus.SCHEDULED}
            or now < session.sales_opens_at
        ):
            return 0
        entries = connection.execute(
            select(WAIT_ENTRIES)
            .where(WAIT_ENTRIES.c.session_id == session.id, WAIT_ENTRIES.c.state == "waiting")
            .order_by(WAIT_ENTRIES.c.sequence)
            .with_for_update()
        ).all()
        types = {
            row.id: row
            for row in connection.execute(
                select(TICKET_TYPES)
                .where(TICKET_TYPES.c.session_id == session.id)
                .order_by(TICKET_TYPES.c.id)
                .with_for_update()
            )
        }
        promoted = 0
        for entry in entries:
            # An earlier promotion may have superseded another type for this identity.
            current = connection.execute(
                select(WAIT_ENTRIES.c.state).where(WAIT_ENTRIES.c.id == entry.id).with_for_update()
            ).scalar_one()
            if current != "waiting":
                continue
            claims = self.store.current_claims(connection, session.id)
            if any(row.identity_key == entry.identity_key for row in claims):
                connection.execute(
                    WAIT_ENTRIES.update()
                    .where(WAIT_ENTRIES.c.id == entry.id)
                    .values(state="superseded")
                )
                continue
            item = types.get(entry.ticket_type_id)
            if item is None or not item.enabled:
                continue
            seat_id = None
            if item.rules.get("seat_required"):
                occupied = {row.seat_id for row in claims}
                seats = connection.execute(
                    select(SESSION_SEATS)
                    .where(SESSION_SEATS.c.zone_id == item.zone_id)
                    .order_by(SESSION_SEATS.c.label, SESSION_SEATS.c.id)
                    .with_for_update()
                ).all()
                seat_id = next((seat.id for seat in seats if seat.id not in occupied), None)
                if seat_id is None:
                    continue
            request = BookingRequest(
                str(uuid4()),
                session.id,
                (BookingItem(entry.identity_key, item.id, Decimal(item.price), seat_id),),
            )
            identity = connection.execute(
                select(IDENTITIES).where(IDENTITIES.c.identity_key == entry.identity_key)
            ).one()
            buyer = connection.execute(select(USERS).where(USERS.c.id == entry.user_id)).one()
            actor = User(UUID(buyer.id), buyer.username, buyer.account_kind)
            context = AllocationContext(
                session,
                types,
                {entry.identity_key: identity},
                claims,
                actor,
                event,
                request.digest(),
            )
            service = BookingService(self.store)
            try:
                proposed = service.validate_items(connection, request, context)
            except StateConflict:
                continue  # Different ticket types/regions may still have available places.
            order_id = service.persist_order(connection, request, context, proposed, now)
            connection.execute(
                WAIT_ENTRIES.update()
                .where(WAIT_ENTRIES.c.id == entry.id)
                .values(state="promoted", ticket_id=str(proposed[0].id))
            )
            write_audit(
                connection,
                None,
                "waitlist.promoted",
                entry.id,
                object_type="waitlist",
                details={"order_id": order_id, "sequence": entry.sequence},
            )
            self.store.notice(
                connection,
                entry.user_id,
                order_id,
                "候补已递补",
                (
                    "免费票已报名。"
                    if item.price == 0
                    else "名额已锁定，请在递补起算15分钟内付款；不因通知时间顺延。"
                ),
            )
            promoted += 1
        return promoted

    @system_job
    def maintain(self) -> int:
        """Restart-safe queue expiry and promotion; skipped paused queues retain their place."""
        with self.database.transaction() as connection:
            ids = (
                connection.execute(
                    select(WAIT_ENTRIES.c.session_id)
                    .where(WAIT_ENTRIES.c.state == "waiting")
                    .distinct()
                )
                .scalars()
                .all()
            )
        count = 0
        for session_id in ids:
            with self.database.transaction() as connection:
                count += self.promote_locked(connection, session_id)
        return count
