"""Single outward transfer, restricted return, immutable original purchase and new credentials."""

from datetime import timedelta
from uuid import uuid4

from sqlalchemy import select

from ticketing.application.context import AccessDenied, ApplicationError, parse_uuid, write_audit
from ticketing.application.context import system_job
from ticketing.application.workflow import TicketWorkflow
from ticketing.domain.catalog import SalesStatus
from ticketing.domain.common import StateConflict
from ticketing.domain.orders import TicketState
from ticketing.infrastructure.tables import ACTIVE_CLAIMS, TICKETS, USERS, USER_PROFILES
from ticketing.infrastructure.tables.workflows import TICKET_ORIGINS, TRANSFERS, WAIT_ENTRIES


class TransferService(TicketWorkflow):
    """Transfer locks are separate from ticket state and never create extra capacity."""

    def request(self, token: str, ticket_id: str, recipient_username: str) -> str:
        """Recipient must already have a simulated verified self-identity."""
        with self.database.transaction() as connection:
            actor = self.store.participant(connection, token)
            session, order, ticket = self.locked_ticket(connection, ticket_id)
            self.expire_locked(connection, ticket.id)
            ticket = connection.execute(
                select(TICKETS).where(TICKETS.c.id == ticket.id).with_for_update()
            ).one()
            self.require_holder(actor, ticket)
            if (
                not session.transfer_enabled
                or session.sales_status == SalesStatus.CANCELLED
                or ticket.state != TicketState.REGISTERED
                or ticket.paid_price <= 0
                or ticket.transfer_locked
            ):
                raise StateConflict("仅开启转赠、已支付未检票且未锁定的收费票可转赠。")
            cutoff = session.starts_at - timedelta(minutes=30)
            if self.store.now() >= cutoff:
                raise StateConflict("已到开演前30分钟，不能发起或接收转赠。")
            recipient = connection.execute(
                select(USERS).where(USERS.c.username == recipient_username.strip())
            ).first()
            if recipient is None or recipient.id == str(actor.id):
                raise ApplicationError("接收账号不存在，或与当前持票人相同。")
            profile = connection.execute(
                select(USER_PROFILES).where(USER_PROFILES.c.user_id == recipient.id)
            ).first()
            if profile is None:
                raise StateConflict("接收方须先完成平台模拟实名认证。")
            origin = connection.execute(
                select(TICKET_ORIGINS)
                .where(TICKET_ORIGINS.c.ticket_id == ticket.id)
                .with_for_update()
            ).first()
            if origin is None:
                connection.execute(
                    TICKET_ORIGINS.insert().values(
                        ticket_id=ticket.id,
                        identity_key=ticket.identity_key,
                        holder_id=order.buyer_user_id,
                        outward_used=False,
                    )
                )
                origin = connection.execute(
                    select(TICKET_ORIGINS).where(TICKET_ORIGINS.c.ticket_id == ticket.id)
                ).one()
            is_return = ticket.holder_user_id != origin.holder_id
            if is_return and recipient.id != origin.holder_id:
                raise StateConflict("接收方不能再次向第三人转赠，只能原路转回原购买者。")
            if not is_return and origin.outward_used:
                raise StateConflict("该票已使用唯一一次向外成功转赠机会，转回后也不能再次转出。")
            identity = origin.identity_key if is_return else profile.identity_key
            if connection.execute(
                select(ACTIVE_CLAIMS).where(
                    ACTIVE_CLAIMS.c.session_id == session.id,
                    ACTIVE_CLAIMS.c.identity_key == identity,
                    ACTIVE_CLAIMS.c.ticket_id != ticket.id,
                )
            ).first():
                raise StateConflict("接收方在该场次已有有效票或待支付占位。")
            transfer_id = str(uuid4())
            deadline = min(self.store.now() + timedelta(hours=24), cutoff)
            connection.execute(
                TRANSFERS.insert().values(
                    id=transfer_id,
                    ticket_id=ticket.id,
                    sender_id=str(actor.id),
                    recipient_id=recipient.id,
                    recipient_identity=identity,
                    sender_identity=ticket.identity_key,
                    state="pending",
                    is_return=is_return,
                    expires_at=deadline,
                    created_at=self.store.now(),
                )
            )
            connection.execute(
                TICKETS.update()
                .where(TICKETS.c.id == ticket.id)
                .values(transfer_locked=True, version=TICKETS.c.version + 1)
            )
            write_audit(
                connection,
                actor,
                "transfer.requested",
                transfer_id,
                object_type="transfer",
                details={
                    "ticket_id": ticket.id,
                    "is_return": is_return,
                    "expires_at": deadline.isoformat(),
                },
            )
            self.store.notice(
                connection,
                recipient.id,
                transfer_id,
                "收到电子票转赠",
                "请在转赠截止前确认；待接收期间原票被锁定。",
            )
            return transfer_id

    def decide(self, token: str, transfer_id: str, action: str) -> str:
        """Accept/withdraw/reject/expiry compete under the same session and ticket lock."""
        if action not in {"accept", "withdraw", "reject"}:
            raise ApplicationError("未知转赠操作。")
        with self.database.transaction() as connection:
            actor = self.store.participant(connection, token)
            hint = connection.execute(
                select(TRANSFERS).where(TRANSFERS.c.id == parse_uuid(transfer_id))
            ).first()
            if hint is None:
                raise ApplicationError("转赠记录不存在。")
            session, _, ticket = self.locked_ticket(connection, hint.ticket_id)
            transfer = connection.execute(
                select(TRANSFERS).where(TRANSFERS.c.id == hint.id).with_for_update()
            ).one()
            required_id = transfer.sender_id if action == "withdraw" else transfer.recipient_id
            if str(actor.id) != required_id:
                raise AccessDenied("没有该转赠操作的权限。")
            if transfer.state != "pending":
                return transfer.state
            if (
                self.store.now() >= transfer.expires_at
                or self.store.now() >= session.starts_at - timedelta(minutes=30)
            ):
                self.finish_locked(connection, None, transfer, "expired")
                return "expired"
            if (
                session.sales_status == SalesStatus.CANCELLED
                or ticket.state != TicketState.REGISTERED
            ):
                self.finish_locked(connection, None, transfer, "cancelled")
                return "cancelled"
            if action != "accept":
                target = "withdrawn" if action == "withdraw" else "rejected"
                self.finish_locked(connection, actor, transfer, target)
                return target
            if ticket.holder_user_id != transfer.sender_id or not ticket.transfer_locked:
                raise StateConflict("持票人或转赠锁定已变化，请刷新。")
            if connection.execute(
                select(ACTIVE_CLAIMS)
                .where(
                    ACTIVE_CLAIMS.c.session_id == session.id,
                    ACTIVE_CLAIMS.c.identity_key == transfer.recipient_identity,
                    ACTIVE_CLAIMS.c.ticket_id != ticket.id,
                )
                .with_for_update()
            ).first():
                raise StateConflict("接收方已有同场次票或占位，不能接收。")
            # Remove the composite-FK claim before changing the ticket's identity key.
            connection.execute(ACTIVE_CLAIMS.delete().where(ACTIVE_CLAIMS.c.ticket_id == ticket.id))
            self.revoke(connection, ticket.id)
            connection.execute(
                TICKETS.update()
                .where(TICKETS.c.id == ticket.id)
                .values(
                    holder_user_id=transfer.recipient_id,
                    identity_key=transfer.recipient_identity,
                    transfer_locked=False,
                    version=TICKETS.c.version + 1,
                )
            )
            connection.execute(
                ACTIVE_CLAIMS.insert().values(
                    ticket_id=ticket.id,
                    session_id=session.id,
                    identity_key=transfer.recipient_identity,
                    seat_id=ticket.seat_id,
                )
            )
            self.store.issue_credential(connection, ticket.id)
            if not transfer.is_return:
                connection.execute(
                    TICKET_ORIGINS.update()
                    .where(TICKET_ORIGINS.c.ticket_id == ticket.id)
                    .values(outward_used=True)
                )
            self.finish_locked(connection, actor, transfer, "accepted")
            connection.execute(
                WAIT_ENTRIES.update()
                .where(
                    WAIT_ENTRIES.c.session_id == session.id,
                    WAIT_ENTRIES.c.identity_key == transfer.recipient_identity,
                    WAIT_ENTRIES.c.state == "waiting",
                )
                .values(state="superseded")
            )
            return "accepted"

    def finish_locked(self, connection, actor, transfer, state: str) -> None:
        """Finish locked."""
        connection.execute(
            TRANSFERS.update().where(TRANSFERS.c.id == transfer.id).values(state=state)
        )
        connection.execute(
            TICKETS.update()
            .where(TICKETS.c.id == transfer.ticket_id)
            .values(transfer_locked=False, version=TICKETS.c.version + 1)
        )
        write_audit(
            connection,
            actor,
            "transfer." + state,
            transfer.id,
            object_type="transfer",
            details={"ticket_id": transfer.ticket_id, "is_return": transfer.is_return},
        )
        for user_id in (transfer.sender_id, transfer.recipient_id):
            self.store.notice(connection, user_id, transfer.id, "转赠状态更新", state)

    def expire_locked(self, connection, ticket_id: str) -> int:
        """Unlocking never revives state or any credential revoked by another workflow."""
        due = connection.execute(
            select(TRANSFERS)
            .where(
                TRANSFERS.c.ticket_id == ticket_id,
                TRANSFERS.c.state == "pending",
                TRANSFERS.c.expires_at <= self.store.now(),
            )
            .with_for_update()
        ).all()
        for transfer in due:
            self.finish_locked(connection, None, transfer, "expired")
        return len(due)

    @system_job
    def expire_due(self) -> int:
        """Durable pending transfers are recovered after application restart."""
        with self.database.transaction() as connection:
            ids = (
                connection.execute(
                    select(TRANSFERS.c.ticket_id).where(
                        TRANSFERS.c.state == "pending", TRANSFERS.c.expires_at <= self.store.now()
                    )
                )
                .scalars()
                .all()
            )
        count = 0
        for ticket_id in ids:
            with self.database.transaction() as connection:
                self.locked_ticket(connection, ticket_id)
                count += self.expire_locked(connection, ticket_id)
        return count

    def list(self, token: str) -> list[dict]:
        """Both parties retain transfer history, without raw credential or document fields."""
        with self.database.transaction() as connection:
            actor = self.auth.actor(connection, token)
            return [
                dict(row)
                for row in connection.execute(
                    select(TRANSFERS)
                    .where(
                        (TRANSFERS.c.sender_id == str(actor.id))
                        | (TRANSFERS.c.recipient_id == str(actor.id))
                    )
                    .order_by(TRANSFERS.c.created_at.desc())
                ).mappings()
            ]
