"""Approved cancellation invalidates entry first; refund batches freeze their own policy."""

from decimal import Decimal
from uuid import UUID, uuid4

from sqlalchemy import select

from ticketing.application.context import AccessDenied, ApplicationError, parse_uuid, write_audit
from ticketing.application.refunds import RefundService, RefundSpec
from ticketing.application.transfers import TransferService
from ticketing.application.workflow import TicketWorkflow, cents
from ticketing.domain.access import Role
from ticketing.domain.catalog import SalesStatus
from ticketing.domain.common import StateConflict
from ticketing.domain.orders import TicketState
from ticketing.infrastructure.tables import EVENTS, REFUNDS, SESSIONS, TICKETS
from ticketing.infrastructure.tables.processing import RefundState
from ticketing.infrastructure.tables.workflows import (
    CANCELLED_TICKETS,
    CANCELLATION_REQUESTS,
    REFUND_BATCHES,
    REFUND_CASES,
    REFUND_RESULTS,
    TRANSFERS,
    WAIT_ENTRIES,
)


class CancellationService(TicketWorkflow):
    """Scope may be one session or all sessions; untouched sessions retain their state."""

    def direct(
        self,
        token: str,
        event_id: str,
        session_id: str | None,
        reason: str,
        cause: str = "organizer",
    ) -> list[str]:
        """An administrator can cancel without a preceding organizer application."""
        with self.database.transaction() as connection:
            self.auth.require_admin(connection, token)
        request_id = self.request(token, event_id, session_id, reason, cause)
        return self.decide(token, request_id, True, "管理员直接取消：" + reason)

    def request(
        self,
        token: str,
        event_id: str,
        session_id: str | None,
        reason: str,
        cause: str = "organizer",
    ) -> str:
        """Organizer applications do not invalidate tickets until an administrator approves."""
        if not reason.strip() or cause not in {"organizer", "other"}:
            raise ApplicationError("取消须填写具体原因并选择主办方原因或其他原因。")
        with self.database.transaction() as connection:
            actor = self.auth.actor(connection, token)
            event = connection.execute(
                select(EVENTS).where(EVENTS.c.id == parse_uuid(event_id)).with_for_update()
            ).first()
            if event is None:
                raise ApplicationError("活动不存在。")
            if not (
                actor.can_access(Role.ADMINISTRATOR)
                or actor.can_access(Role.ORGANIZER, event_id=UUID(event.id))
            ):
                raise AccessDenied("不能申请取消未授权活动。")
            if session_id:
                session = self.store.lock_session(connection, parse_uuid(session_id))
                if session.event_id != event.id:
                    raise AccessDenied("场次不属于指定活动。")
            request_id = str(uuid4())
            connection.execute(
                CANCELLATION_REQUESTS.insert().values(
                    id=request_id,
                    event_id=event.id,
                    session_id=session_id,
                    applicant_id=str(actor.id),
                    reason=reason.strip(),
                    cause=cause,
                    state="pending",
                )
            )
            write_audit(
                connection,
                actor,
                "cancellation.requested",
                request_id,
                object_type="cancellation",
                reason=reason.strip(),
            )
            return request_id

    def decide(self, token: str, request_id: str, approve: bool, reason: str = "") -> list[str]:
        """Administrator may also create an application and immediately approve it."""
        with self.database.transaction() as connection:
            actor = self.auth.require_admin(connection, token)
            request = connection.execute(
                select(CANCELLATION_REQUESTS)
                .where(CANCELLATION_REQUESTS.c.id == parse_uuid(request_id))
                .with_for_update()
            ).one()
            if request.state == "approved":
                statement = (
                    select(REFUND_BATCHES.c.id)
                    .join(SESSIONS, SESSIONS.c.id == REFUND_BATCHES.c.session_id)
                    .where(SESSIONS.c.event_id == request.event_id)
                )
                if request.session_id:
                    statement = statement.where(SESSIONS.c.id == request.session_id)
                return list(connection.execute(statement).scalars())
            if request.state != "pending":
                raise StateConflict("取消申请已处理。")
            if not approve and not reason.strip():
                raise ApplicationError("驳回须填写原因。")
            result = []
            if approve:
                connection.execute(
                    select(EVENTS.c.id).where(EVENTS.c.id == request.event_id).with_for_update()
                ).one()
                statement = select(SESSIONS.c.id).where(SESSIONS.c.event_id == request.event_id)
                if request.session_id:
                    statement = statement.where(SESSIONS.c.id == request.session_id)
                for session_id in connection.execute(statement.order_by(SESSIONS.c.id)).scalars():
                    result.append(
                        self.cancel_locked(
                            connection, actor, session_id, request.reason, request.cause
                        )
                    )
            connection.execute(
                CANCELLATION_REQUESTS.update()
                .where(CANCELLATION_REQUESTS.c.id == request.id)
                .values(state="approved" if approve else "rejected", review_reason=reason)
            )
            write_audit(
                connection,
                actor,
                "cancellation.approved" if approve else "cancellation.rejected",
                request.id,
                object_type="cancellation",
                reason=reason,
            )
            return result

    def cancel_locked(self, connection, actor, session_id: str, reason: str, cause: str) -> str:
        """Entry rights are invalidated atomically, without waiting for refund-channel success."""
        session = self.store.lock_session(connection, session_id)
        existing = connection.execute(
            select(REFUND_BATCHES.c.id).where(REFUND_BATCHES.c.session_id == session.id)
        ).scalar_one_or_none()
        if existing:
            return existing
        batch_id = str(uuid4())
        connection.execute(
            REFUND_BATCHES.insert().values(
                id=batch_id,
                session_id=session.id,
                cancelled_at=self.store.now(),
                cause=cause,
                reason=reason,
                checked_ratio=Decimal("100"),
            )
        )
        connection.execute(
            SESSIONS.update()
            .where(SESSIONS.c.id == session.id)
            .values(sales_status=SalesStatus.CANCELLED, version=SESSIONS.c.version + 1)
        )
        tickets = connection.execute(
            select(TICKETS)
            .where(TICKETS.c.session_id == session.id)
            .order_by(TICKETS.c.order_id, TICKETS.c.id)
            .with_for_update()
        ).all()
        orders = set()
        for ticket in tickets:
            if ticket.state in {
                TicketState.CANCELLED,
                TicketState.REFUNDED,
                TicketState.INVALIDATED,
            }:
                continue
            connection.execute(
                CANCELLED_TICKETS.insert().values(
                    ticket_id=ticket.id, batch_id=batch_id, previous_state=ticket.state
                )
            )
            target = (
                TicketState.CANCELLED
                if ticket.state == TicketState.PENDING_PAYMENT
                else TicketState.INVALIDATED
            )
            connection.execute(
                TICKETS.update()
                .where(TICKETS.c.id == ticket.id)
                .values(state=target, transfer_locked=False, version=TICKETS.c.version + 1)
            )
            self.release(connection, ticket)
            self.audit_state(connection, actor, "ticket.session_cancelled", ticket, target)
            orders.add(ticket.order_id)
        for order_id in orders:
            self.refresh_order(connection, order_id)
        for transfer in connection.execute(
            select(TRANSFERS)
            .join(TICKETS, TICKETS.c.id == TRANSFERS.c.ticket_id)
            .where(TICKETS.c.session_id == session.id, TRANSFERS.c.state == "pending")
            .with_for_update()
        ).all():
            TransferService(self.store).finish_locked(connection, actor, transfer, "cancelled")
        for entry in connection.execute(
            select(WAIT_ENTRIES)
            .where(WAIT_ENTRIES.c.session_id == session.id, WAIT_ENTRIES.c.state == "waiting")
            .with_for_update()
        ).all():
            connection.execute(
                WAIT_ENTRIES.update().where(WAIT_ENTRIES.c.id == entry.id).values(state="expired")
            )
            write_audit(connection, actor, "waitlist.cancelled", entry.id, object_type="waitlist")
            self.store.notice(connection, entry.user_id, session.id, "候补因场次取消结束", reason)
        self.tell_affected(
            connection, session.id, "场次已取消", reason + "；入场资格已失效，退款进度独立查询。"
        )
        write_audit(
            connection,
            actor,
            "session.cancelled",
            session.id,
            object_type="session",
            reason=reason,
            details={"batch_id": batch_id, "cause": cause},
        )
        return batch_id

    def set_ratio(self, token: str, batch_id: str, ratio: Decimal, reason: str) -> None:
        """Log rejected frozen changes outside an exception rollback as well as accepted changes."""
        if (
            not ratio.is_finite()
            or not Decimal("0") <= ratio <= Decimal("100")
            or not reason.strip()
        ):
            raise ApplicationError("退款比例须在0%～100%，并填写具体原因。")
        if ratio.quantize(Decimal("0.01")) != ratio:
            raise ApplicationError("退款比例最多保留两位小数，避免数据库隐式舍入。")
        frozen = False
        with self.database.transaction() as connection:
            actor = self.auth.require_admin(connection, token)
            hint = connection.execute(
                select(REFUND_BATCHES).where(REFUND_BATCHES.c.id == parse_uuid(batch_id))
            ).one()
            self.store.lock_session(connection, hint.session_id)
            batch = connection.execute(
                select(REFUND_BATCHES).where(REFUND_BATCHES.c.id == hint.id).with_for_update()
            ).one()
            frozen = batch.frozen_at is not None
            if batch.cause != "organizer":
                raise StateConflict("非主办方原因取消时，已检票付费票按已确认规则全额退款，不允许调整比例。")
            if not frozen:
                connection.execute(
                    REFUND_BATCHES.update()
                    .where(REFUND_BATCHES.c.id == batch.id)
                    .values(checked_ratio=ratio, adjustment_reason=reason.strip())
                )
                self.tell_affected(
                    connection,
                    batch.session_id,
                    "取消退款比例已调整",
                    f"已检票票据比例调整为{ratio}%；原因：{reason}",
                )
            write_audit(
                connection,
                actor,
                "refund_batch.ratio_change",
                batch.id,
                object_type="refund_batch",
                reason=reason,
                result="denied" if frozen else "success",
                details={
                    "before": str(batch.checked_ratio),
                    "requested": str(ratio),
                    "frozen": frozen,
                },
            )
        if frozen:
            raise StateConflict("退款批次已启动并冻结比例，不能通过重试或修改改变金额。")

    def start_batch(self, token: str, batch_id: str) -> list[str]:
        """Freeze and prepare per-ticket amounts, applying known older results before netting."""
        with self.database.transaction() as connection:
            actor = self.auth.require_admin(connection, token)
            hint = connection.execute(
                select(REFUND_BATCHES).where(REFUND_BATCHES.c.id == parse_uuid(batch_id))
            ).one()
            session = self.store.lock_session(connection, hint.session_id)
            batch = connection.execute(
                select(REFUND_BATCHES).where(REFUND_BATCHES.c.id == hint.id).with_for_update()
            ).one()
            if batch.frozen_at is not None:
                return list(
                    connection.execute(
                        select(REFUND_CASES.c.refund_id)
                        .where(REFUND_CASES.c.batch_id == batch.id)
                        .with_for_update()
                    ).scalars()
                )
            checked_ratio = (
                batch.checked_ratio if batch.cause == "organizer" else Decimal("100")
            )
            connection.execute(
                REFUND_BATCHES.update()
                .where(REFUND_BATCHES.c.id == batch.id)
                .values(
                    checked_ratio=checked_ratio,
                    adjustment_reason=(
                        batch.adjustment_reason if batch.cause == "organizer" else None
                    ),
                    frozen_at=self.store.now(),
                )
            )
            service = RefundService(self.store)
            result = []
            for cancelled in connection.execute(
                select(CANCELLED_TICKETS)
                .where(CANCELLED_TICKETS.c.batch_id == batch.id)
                .order_by(CANCELLED_TICKETS.c.ticket_id)
            ).all():
                _, order, ticket = self.locked_ticket(connection, cancelled.ticket_id)
                if (
                    ticket.paid_price <= 0
                    or cancelled.previous_state == TicketState.PENDING_PAYMENT
                ):
                    continue
                # Settle already-recorded channel facts; supersede requests never sent to a channel.
                for previous in connection.execute(
                    select(REFUNDS)
                    .join(REFUND_CASES, REFUND_CASES.c.refund_id == REFUNDS.c.id)
                    .where(
                        REFUNDS.c.ticket_id == ticket.id,
                        REFUNDS.c.state == RefundState.PENDING,
                        REFUND_CASES.c.kind == "normal",
                    )
                    .with_for_update()
                ).all():
                    # The receipt may have committed after the transaction read its batch hint.
                    known = connection.execute(
                        select(REFUND_RESULTS)
                        .where(REFUND_RESULTS.c.refund_id == previous.id)
                        .with_for_update()
                    ).first()
                    if known:
                        service.apply_locked(connection, session, order, ticket, previous.id, actor)
                    else:
                        connection.execute(
                            REFUNDS.update()
                            .where(REFUNDS.c.id == previous.id)
                            .values(state=RefundState.FAILED)
                        )
                        connection.execute(
                            REFUND_CASES.update()
                            .where(REFUND_CASES.c.refund_id == previous.id)
                            .values(superseded=True)
                        )
                if (
                    batch.cancelled_at >= session.ends_at
                    or cancelled.previous_state == TicketState.ABSENT
                ):
                    continue  # Completely ended sessions do not trigger a refund, even a zero-value one.
                ratio = Decimal("100")
                if cancelled.previous_state == TicketState.CHECKED_IN:
                    ratio = checked_ratio
                refunded = service.successful_total_locked(connection, ticket.id)
                amount = max(Decimal("0"), cents(ticket.paid_price * ratio / 100) - refunded)
                payment = service.original_payment(connection, order.id)
                refund_id = service.create_case(
                    connection,
                    RefundSpec(
                        key="cancel:" + batch.id + ":" + ticket.id,
                        payment_id=payment.id,
                        ticket_id=ticket.id,
                        amount=amount,
                        kind="cancellation",
                        ratio=ratio,
                        reason=batch.reason,
                        batch_id=batch.id,
                    ),
                )
                result.append(refund_id)
                if amount == 0:
                    connection.execute(
                        REFUNDS.update()
                        .where(REFUNDS.c.id == refund_id)
                        .values(state=RefundState.SUCCEEDED, completed_at=self.store.now())
                    )
            write_audit(
                connection,
                actor,
                "refund_batch.started",
                batch.id,
                object_type="refund_batch",
                details={"frozen_ratio": str(checked_ratio), "refunds": len(result)},
            )
            self.tell_affected(
                connection,
                session.id,
                "取消退款批次已启动",
                f"已检票退款比例冻结为{checked_ratio}%；退款回原支付账户。",
            )
            return result

    def list(self, token: str) -> dict:
        """Management screens show only applications and batches in current authorized scope."""
        with self.database.transaction() as connection:
            actor = self.auth.actor(connection, token)
            allowed = [
                row.id
                for row in connection.execute(select(SESSIONS)).all()
                if actor.can_access(Role.ADMINISTRATOR)
                or actor.can_access(Role.ORGANIZER, event_id=UUID(row.event_id))
            ]
            event_ids = set(
                connection.execute(
                    select(SESSIONS.c.event_id).where(SESSIONS.c.id.in_(allowed))
                ).scalars()
            )
            return {
                "requests": [
                    dict(row)
                    for row in connection.execute(
                        select(CANCELLATION_REQUESTS).where(
                            CANCELLATION_REQUESTS.c.event_id.in_(event_ids)
                        )
                    ).mappings()
                ],
                "batches": [
                    dict(row)
                    for row in connection.execute(
                        select(REFUND_BATCHES).where(REFUND_BATCHES.c.session_id.in_(allowed))
                    ).mappings()
                ],
            }
