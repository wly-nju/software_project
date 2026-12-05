"""Shared ticket persistence, lock ordering and once-only expiry effects."""

from datetime import datetime
from uuid import uuid4

from sqlalchemy import select

from ticketing.application.auth import AuthService
from ticketing.application.context import AccessDenied, ApplicationError, parse_uuid, write_audit
from ticketing.domain.access import Role
from ticketing.domain.common import require_aware, utc_now
from ticketing.domain.orders import OrderState, TicketState
from ticketing.infrastructure.privacy import Privacy, credential_digest
from ticketing.infrastructure.tables import (
    ACTIVE_CLAIMS,
    CREDENTIALS,
    NOTIFICATIONS,
    ORDERS,
    SESSIONS,
    TICKETS,
    TICKET_TYPES,
)
from ticketing.infrastructure.tables.workflows import NOTIFICATION_DELIVERIES


class TicketStore:
    """All allocation writers take the session lock before orders/tickets/claims."""

    def __init__(self, auth: AuthService, privacy: Privacy, clock=utc_now) -> None:
        """Init."""
        self.auth, self.privacy, self.clock = auth, privacy, clock
        self.database = auth.database
        self.allocation_handler = None

    def now(self) -> datetime:
        """Only an application clock supplies timestamps; forms cannot choose paidAt."""
        value = self.clock()
        require_aware(value)
        return value

    def participant(self, connection, token: str):
        """Ordinary participation is implicit, without locking another buyer's user row."""
        actor = self.auth.actor(connection, token)
        if not actor.can_access(Role.PARTICIPANT):
            raise AccessDenied("请使用普通账号报名和模拟支付。")
        return actor

    @staticmethod
    def lock_session(connection, session_id: str):
        """Take the shared allocation mutex for this session."""
        session = connection.execute(
            select(SESSIONS).where(SESSIONS.c.id == parse_uuid(session_id)).with_for_update()
        ).first()
        if session is None:
            raise ApplicationError("场次不存在。")
        return session

    def lock_order(self, connection, order_id: str):
        """Immutable routing fields may be read first; state is read after the session lock."""
        order_id = parse_uuid(order_id)
        hint = connection.execute(
            select(ORDERS.c.session_id).where(ORDERS.c.id == parse_uuid(order_id))
        ).first()
        if hint is None:
            raise ApplicationError("订单不存在。")
        session = self.lock_session(connection, hint.session_id)
        order = connection.execute(
            select(ORDERS).where(ORDERS.c.id == order_id).with_for_update()
        ).one()
        return session, order

    @staticmethod
    def tickets(connection, order_id: str, *, lock: bool = False):
        """Read child tickets in a stable order for result application."""
        statement = select(TICKETS).where(TICKETS.c.order_id == order_id).order_by(TICKETS.c.id)
        return connection.execute(statement.with_for_update() if lock else statement).all()

    @staticmethod
    def current_claims(connection, session_id: str):
        """A locking read avoids stale repeatable-read snapshots after waiting for a session."""
        statement = (
            select(
                ACTIVE_CLAIMS.c.ticket_id,
                ACTIVE_CLAIMS.c.identity_key,
                ACTIVE_CLAIMS.c.seat_id,
                TICKETS.c.ticket_type_id,
                TICKET_TYPES.c.zone_id,
            )
            .join(TICKETS, TICKETS.c.id == ACTIVE_CLAIMS.c.ticket_id)
            .join(TICKET_TYPES, TICKET_TYPES.c.id == TICKETS.c.ticket_type_id)
            .where(ACTIVE_CLAIMS.c.session_id == session_id)
            .with_for_update()
        )
        return connection.execute(statement).all()

    def issue_credential(self, connection, ticket_id: str) -> None:
        """Generate once; plaintext credentials are reconstructed only for current holders."""
        credential_id = str(uuid4())
        token = self.privacy.credential(ticket_id, credential_id)
        connection.execute(
            CREDENTIALS.insert().values(
                id=credential_id, ticket_id=ticket_id, token_digest=credential_digest(token)
            )
        )

    @staticmethod
    def notice(connection, user_id: str, object_id: str, subject: str, body: str) -> None:
        """Store a private notice in the same transaction as its business outcome."""
        notification_id = str(uuid4())
        connection.execute(
            NOTIFICATIONS.insert().values(
                id=notification_id,
                recipient_user_id=user_id,
                object_id=object_id,
                subject=subject,
                body=body,
            )
        )
        connection.execute(NOTIFICATION_DELIVERIES.insert().values(notification_id=notification_id))

    def rebalance(self, connection, session_id: str) -> int:
        """The composition root binds the priority allocator; storage has no service import cycle."""
        return self.allocation_handler(connection, session_id) if self.allocation_handler else 0

    def expire_locked(self, connection, order, now: datetime) -> bool:
        """Only pending paid tickets expire; already-registered free tickets survive."""
        if (
            order.state != OrderState.PENDING_PAYMENT
            or order.pay_deadline is None
            or now < order.pay_deadline
        ):
            return False
        tickets = self.tickets(connection, order.id, lock=True)
        pending = [item.id for item in tickets if item.state == TicketState.PENDING_PAYMENT]
        active_free = any(
            item.state
            in {
                TicketState.REGISTERED,
                TicketState.CHECKED_IN,
                TicketState.ABSENT,
                TicketState.REFUNDING,
            }
            for item in tickets
        )
        if pending:
            connection.execute(
                TICKETS.update()
                .where(TICKETS.c.id.in_(pending))
                .values(state=TicketState.CANCELLED, version=TICKETS.c.version + 1)
            )
            connection.execute(ACTIVE_CLAIMS.delete().where(ACTIVE_CLAIMS.c.ticket_id.in_(pending)))
            connection.execute(
                CREDENTIALS.update()
                .where(CREDENTIALS.c.ticket_id.in_(pending), CREDENTIALS.c.revoked_at.is_(None))
                .values(revoked_at=now)
            )
        target = OrderState.CONFIRMED if active_free else OrderState.CLOSED
        connection.execute(
            ORDERS.update()
            .where(ORDERS.c.id == order.id)
            .values(state=target, version=ORDERS.c.version + 1)
        )
        write_audit(
            connection,
            None,
            "order.payment_expired",
            order.id,
            object_type="order",
            details={"cancelled_paid_tickets": len(pending), "state": target},
        )
        self.notice(
            connection,
            order.buyer_user_id,
            order.id,
            "待支付票据已超时",
            "收费票未在15分钟内付款，相关占位已释放；同单已报名免费票保持有效。",
        )
        self.rebalance(connection, order.session_id)
        return True

    def expire_session(self, connection, session_id: str, now: datetime) -> int:
        """Caller holds the session lock; close all due orders before allocating new places."""
        orders = connection.execute(
            select(ORDERS)
            .where(
                ORDERS.c.session_id == session_id,
                ORDERS.c.state == OrderState.PENDING_PAYMENT,
                ORDERS.c.pay_deadline <= now,
            )
            .order_by(ORDERS.c.id)
            .with_for_update()
        ).all()
        return sum(self.expire_locked(connection, order, now) for order in orders)
