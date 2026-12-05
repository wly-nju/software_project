"""Shared authority, locking and terminal effects used by ticket workflows."""

from decimal import Decimal, ROUND_HALF_UP
from uuid import UUID

from sqlalchemy import select

from ticketing.application.context import AccessDenied, ApplicationError, parse_uuid, write_audit
from ticketing.domain.access import Role
from ticketing.domain.orders import OrderState, TicketState
from ticketing.infrastructure.tables import ACTIVE_CLAIMS, CREDENTIALS, ORDERS, TICKETS


def cents(value: Decimal) -> Decimal:
    """CONF-L3-005: round monetary results to cents, using decimal half-up."""
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


class TicketWorkflow:
    """Session -> order -> ticket is the common mutable-ticket lock order."""

    def __init__(self, store) -> None:
        """Init."""
        self.store, self.auth, self.database = store, store.auth, store.database

    def locked_ticket(self, connection, ticket_id: str):
        """Route using immutable IDs, then obtain authoritative locked state."""
        hint = connection.execute(
            select(TICKETS.c.order_id).where(TICKETS.c.id == parse_uuid(ticket_id))
        ).first()
        if hint is None:
            raise ApplicationError("票据不存在。")
        session, order = self.store.lock_order(connection, hint.order_id)
        ticket = connection.execute(
            select(TICKETS).where(TICKETS.c.id == parse_uuid(ticket_id)).with_for_update()
        ).one()
        return session, order, ticket

    @staticmethod
    def manage(actor, session) -> None:
        """Administrative or activity-scoped management, never an inferred global role."""
        if not (
            actor.can_access(Role.ADMINISTRATOR)
            or actor.can_access(Role.ORGANIZER, event_id=UUID(session.event_id))
        ):
            raise AccessDenied("没有该活动的管理权限。")

    @staticmethod
    def require_holder(actor, ticket) -> None:
        """The current holder may transfer; only the original buyer may request refunds."""
        if ticket.holder_user_id != str(actor.id):
            raise AccessDenied("只能操作本人当前持有的票。")

    def revoke(self, connection, ticket_id: str) -> None:
        """A revoked credential is retained permanently and never reactivated."""
        connection.execute(
            CREDENTIALS.update()
            .where(CREDENTIALS.c.ticket_id == ticket_id, CREDENTIALS.c.revoked_at.is_(None))
            .values(revoked_at=self.store.now())
        )

    def release(self, connection, ticket) -> None:
        """Caller owns the session lock; deleting an absent claim is harmless."""
        connection.execute(ACTIVE_CLAIMS.delete().where(ACTIVE_CLAIMS.c.ticket_id == ticket.id))
        self.revoke(connection, ticket.id)

    @staticmethod
    def refresh_order(connection, order_id: str) -> None:
        """Child state is authoritative; order totals remain the original transaction snapshot."""
        states = set(
            connection.execute(
                select(TICKETS.c.state).where(TICKETS.c.order_id == order_id)
            ).scalars()
        )
        state = (
            OrderState.PENDING_PAYMENT
            if TicketState.PENDING_PAYMENT in states
            else (
                OrderState.CONFIRMED
                if states
                & {
                    TicketState.REGISTERED,
                    TicketState.REFUNDING,
                    TicketState.CHECKED_IN,
                    TicketState.ABSENT,
                }
                else OrderState.CLOSED
            )
        )
        connection.execute(
            ORDERS.update()
            .where(ORDERS.c.id == order_id)
            .values(state=state, version=ORDERS.c.version + 1)
        )

    def tell_affected(self, connection, session_id: str, subject: str, body: str) -> None:
        """Notify original buyers and current holders once each for the given business event."""
        rows = connection.execute(
            select(ORDERS.c.buyer_user_id, TICKETS.c.holder_user_id)
            .join(TICKETS, TICKETS.c.order_id == ORDERS.c.id)
            .where(TICKETS.c.session_id == session_id)
        ).all()
        for user_id in {value for row in rows for value in row}:
            self.store.notice(connection, user_id, session_id, subject, body)

    def audit_state(self, connection, actor, action: str, ticket, target: str) -> None:
        """Keep a small before/after record without raw documents or credential tokens."""
        write_audit(
            connection,
            actor,
            action,
            ticket.id,
            object_type="ticket",
            details={"before": ticket.state, "after": target, "session_id": ticket.session_id},
        )
