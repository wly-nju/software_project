"""Refund applications, cent-accurate snapshot pricing and durable simulated results."""

from datetime import timedelta
from dataclasses import dataclass
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import select

from ticketing.application.context import AccessDenied, ApplicationError, parse_uuid, write_audit
from ticketing.application.transfers import TransferService
from ticketing.application.context import system_job
from ticketing.application.workflow import TicketWorkflow, cents
from ticketing.domain.access import Role
from ticketing.domain.catalog import SalesStatus
from ticketing.domain.common import StateConflict
from ticketing.domain.orders import PaymentState, TicketState
from ticketing.infrastructure.tables import ORDERS, PAYMENTS, REFUNDS, TICKETS
from ticketing.infrastructure.tables.processing import RefundState
from ticketing.infrastructure.tables.workflows import REFUND_CASES, REFUND_RESULTS, SESSION_POLICIES


@dataclass(frozen=True, kw_only=True)
class RefundSpec:  # pylint: disable=too-many-instance-attributes
    """Explicit immutable refund record fields prevent mixing positional amounts and ratios."""

    key: str
    payment_id: str
    ticket_id: str
    amount: Decimal
    kind: str
    ratio: Decimal
    reason: str
    batch_id: str | None = None


class RefundService(TicketWorkflow):
    """Only successful refunds release ordinary occupied stock; cancellation stays invalid."""

    def __init__(self, store):
        """Init."""
        super().__init__(store)
        self._deferred: set[str] = set()

    def cancel_free(self, token: str, ticket_id: str) -> None:
        """Exactly 24 hours before start is already outside the ordinary cancellation window."""
        with self.database.transaction() as connection:
            actor = self.store.participant(connection, token)
            session, order, ticket = self.locked_ticket(connection, ticket_id)
            self.require_holder(actor, ticket)
            if ticket.state == TicketState.CANCELLED and ticket.paid_price == 0:
                return
            if (
                ticket.paid_price != 0
                or ticket.state != TicketState.REGISTERED
                or ticket.transfer_locked
                or session.sales_status == SalesStatus.CANCELLED
                or self.store.now() >= session.starts_at - timedelta(hours=24)
            ):
                raise StateConflict("免费票仅在开演前24小时以外、未检票且未锁定时可取消。")
            connection.execute(
                TICKETS.update()
                .where(TICKETS.c.id == ticket.id)
                .values(state=TicketState.CANCELLED, version=TICKETS.c.version + 1)
            )
            self.release(connection, ticket)
            self.refresh_order(connection, order.id)
            self.audit_state(
                connection, actor, "ticket.free_cancelled", ticket, TicketState.CANCELLED
            )
            self.store.notice(
                connection,
                order.buyer_user_id,
                order.id,
                "免费报名已取消",
                "名额已释放，历史保留。",
            )
            self.store.rebalance(connection, session.id)

    def cancel_pending(self, token: str, order_id: str) -> None:
        """Declining a promoted order exits that queue; already registered free tickets remain."""
        with self.database.transaction() as connection:
            actor = self.store.participant(connection, token)
            session, order = self.store.lock_order(connection, parse_uuid(order_id))
            if order.buyer_user_id != str(actor.id):
                raise AccessDenied("只能取消本人待支付订单。")
            pending = [
                row
                for row in self.store.tickets(connection, order.id, lock=True)
                if row.state == TicketState.PENDING_PAYMENT
            ]
            if not pending:
                return
            for ticket in pending:
                connection.execute(
                    TICKETS.update()
                    .where(TICKETS.c.id == ticket.id)
                    .values(state=TicketState.CANCELLED, version=TICKETS.c.version + 1)
                )
                self.release(connection, ticket)
            self.refresh_order(connection, order.id)
            write_audit(
                connection,
                actor,
                "order.pending_cancelled",
                order.id,
                object_type="order",
                details={"cancelled_paid_tickets": len(pending)},
            )
            self.store.notice(
                connection,
                order.buyer_user_id,
                order.id,
                "已取消待支付收费票",
                "免费票保持原状态。",
            )
            self.store.rebalance(connection, session.id)

    def quote_locked(self, connection, session, ticket) -> tuple[Decimal, Decimal]:
        """Use transaction snapshot terms; an approved postponement permits a full refund."""
        now = self.store.now()
        policy = connection.execute(
            select(SESSION_POLICIES).where(SESSION_POLICIES.c.session_id == session.id)
        ).first()
        if (
            policy
            and policy.postponed_at
            and ticket.created_at <= policy.postponed_at
            and now < session.starts_at
        ):
            return Decimal("100"), cents(ticket.paid_price)
        start = ticket.rule_snapshot.get("starts_at")
        from datetime import datetime  # pylint: disable=import-outside-toplevel

        starts = datetime.fromisoformat(start) if start else session.starts_at
        remaining = starts - now
        if remaining <= timedelta(hours=24):
            raise StateConflict("到开演前24小时及以后不接受普通退票。")
        fee_rate = (
            Decimal("0")
            if remaining > timedelta(days=7)
            else Decimal("0.10") if remaining > timedelta(days=3) else Decimal("0.30")
        )
        amount = cents(ticket.paid_price) - cents(ticket.paid_price * fee_rate)
        return (Decimal("1") - fee_rate) * 100, amount

    def request(self, token: str, ticket_ids: list[str], request_id: str) -> list[str]:
        """One application atomically validates all selected tickets and freezes quoted amounts."""
        request_id = parse_uuid(request_id)
        ids = sorted({parse_uuid(value) for value in ticket_ids})
        if not ids or len(ids) != len(ticket_ids):
            raise ApplicationError("请选择不重复的子票。")
        prefix = "normal:" + request_id + ":"
        with self.database.request_transaction(request_id, kind="refund") as connection:
            actor = self.store.participant(connection, token)
            previous = connection.execute(
                select(REFUNDS).where(REFUNDS.c.refund_key.like(prefix + "%"))
            ).all()
            if previous:
                actual = sorted(row.ticket_id for row in previous)
                if actual != ids:
                    raise StateConflict("该退票请求号已绑定不同子票。")
                for row in previous:
                    _, order, _ = self.locked_ticket(connection, row.ticket_id)
                    if order.buyer_user_id != str(actor.id):
                        raise AccessDenied("不能重试他人的退票请求。")
                return [row.id for row in previous]
            hint = (
                connection.execute(select(TICKETS.c.session_id).where(TICKETS.c.id.in_(ids)))
                .scalars()
                .all()
            )
            if len(hint) != len(ids) or len(set(hint)) != 1:
                raise ApplicationError("一次退票请选择同一场次的有效子票。")
            self.store.lock_session(connection, hint[0])
            proposals = []
            for ticket_id in ids:
                session, order, ticket = self.locked_ticket(connection, ticket_id)
                TransferService(self.store).expire_locked(connection, ticket.id)
                ticket = connection.execute(
                    select(TICKETS).where(TICKETS.c.id == ticket.id).with_for_update()
                ).one()
                if order.buyer_user_id != str(actor.id) or ticket.holder_user_id != str(actor.id):
                    raise AccessDenied("需先转回原购买者，再由原购买者申请退票。")
                if (
                    ticket.state != TicketState.REGISTERED
                    or ticket.transfer_locked
                    or ticket.paid_price <= 0
                    or session.sales_status == SalesStatus.CANCELLED
                ):
                    raise StateConflict("仅未检票、未锁定且有效的收费票可申请普通退票。")
                payment = self.original_payment(connection, order.id)
                ratio, amount = self.quote_locked(connection, session, ticket)
                proposals.append((ticket, order, payment, ratio, amount))
            result = []
            for ticket, order, payment, ratio, amount in proposals:
                refund_id = self.create_case(
                    connection,
                    RefundSpec(
                        key=prefix + ticket.id,
                        payment_id=payment.id,
                        ticket_id=ticket.id,
                        amount=amount,
                        kind="normal",
                        ratio=ratio,
                        reason="普通退票（含符合条件的延期全退）",
                    ),
                )
                connection.execute(
                    TICKETS.update()
                    .where(TICKETS.c.id == ticket.id)
                    .values(state=TicketState.REFUNDING, version=TICKETS.c.version + 1)
                )
                self.audit_state(
                    connection, actor, "refund.requested", ticket, TicketState.REFUNDING
                )
                self.store.notice(
                    connection,
                    order.buyer_user_id,
                    order.id,
                    "退票申请已创建",
                    f"应退{amount:.2f}元，退款完成前继续占位且禁止检票。",
                )
                result.append(refund_id)
            return result

    @staticmethod
    def original_payment(connection, order_id: str):
        """Anomaly/late-success payment attempts never become the ticket's original funding."""
        row = connection.execute(
            select(PAYMENTS)
            .where(PAYMENTS.c.order_id == order_id, PAYMENTS.c.state == PaymentState.SUCCEEDED)
            .order_by(PAYMENTS.c.created_at)
        ).first()
        if row is None:
            raise StateConflict("未找到对应的有效原支付流水。")
        return row

    @staticmethod
    def successful_total_locked(connection, ticket_id: str) -> Decimal:
        """Read current successful refunds while the caller holds the session lock."""
        amounts = connection.scalars(
            select(REFUNDS.c.amount)
            .where(REFUNDS.c.ticket_id == ticket_id, REFUNDS.c.state == RefundState.SUCCEEDED)
            .with_for_update()
        )
        return sum(amounts, Decimal("0"))

    @staticmethod
    def create_case(connection, spec: RefundSpec) -> str:
        """Unique business keys protect repeated batch starts and repeated callbacks."""
        existing = connection.execute(
            select(REFUNDS.c.id).where(REFUNDS.c.refund_key == spec.key)
        ).scalar_one_or_none()
        if existing:
            return existing
        refund_id = str(uuid4())
        connection.execute(
            REFUNDS.insert().values(
                id=refund_id,
                refund_key=spec.key,
                payment_id=spec.payment_id,
                ticket_id=spec.ticket_id,
                amount=spec.amount,
                state=RefundState.PENDING,
                reason=spec.reason,
            )
        )
        connection.execute(
            REFUND_CASES.insert().values(
                refund_id=refund_id, kind=spec.kind, ratio=spec.ratio, batch_id=spec.batch_id
            )
        )
        return refund_id

    def simulate(
        self, token: str, refund_id: str, *, success: bool, defer_result: bool = False
    ) -> str:
        """A channel record is durable before application; failed cancellations retry one case."""
        refund_id = parse_uuid(refund_id)
        with self.database.transaction() as connection:
            actor = self.auth.actor(connection, token)
            hint = connection.execute(select(REFUNDS).where(REFUNDS.c.id == refund_id)).first()
            if hint is None or hint.ticket_id is None:
                raise ApplicationError("请在异常支付入口处理该笔退款。")
            _, order, _ = self.locked_ticket(connection, hint.ticket_id)
            if not (order.buyer_user_id == str(actor.id) or actor.can_access(Role.ADMINISTRATOR)):
                raise AccessDenied("不能处理他人的退款。")
            refund = connection.execute(
                select(REFUNDS).where(REFUNDS.c.id == refund_id).with_for_update()
            ).one()
            case = connection.execute(
                select(REFUND_CASES).where(REFUND_CASES.c.refund_id == refund_id).with_for_update()
            ).one()
            if refund.state == RefundState.SUCCEEDED or case.superseded:
                return refund_id
            if refund.state == RefundState.FAILED and case.kind == "normal":
                raise StateConflict(
                    "普通退票失败已恢复报名；如需继续退票，请重新申请以校验当前时限。"
                )
            prior = connection.execute(
                select(REFUND_RESULTS)
                .where(REFUND_RESULTS.c.refund_id == refund_id)
                .with_for_update()
            ).first()
            if prior and prior.delivered_at is None:
                if prior.success != success:
                    raise StateConflict("已有待处理的渠道结果，请先投递原结果。")
            elif prior:
                connection.execute(
                    REFUND_RESULTS.update()
                    .where(REFUND_RESULTS.c.refund_id == refund_id)
                    .values(success=success, recorded_at=self.store.now(), delivered_at=None)
                )
                connection.execute(
                    REFUNDS.update()
                    .where(REFUNDS.c.id == refund_id)
                    .values(state=RefundState.PENDING, version=REFUNDS.c.version + 1)
                )
            else:
                connection.execute(
                    REFUND_RESULTS.insert().values(
                        refund_id=refund_id, success=success, recorded_at=self.store.now()
                    )
                )
            write_audit(
                connection,
                actor,
                "refund.simulated_result",
                refund_id,
                object_type="refund",
                details={"success": success, "amount": str(refund.amount)},
            )
        if defer_result:
            self._deferred.add(refund_id)
        if not defer_result:
            self.deliver(token, refund_id)
        return refund_id

    def deliver(self, token: str, refund_id: str) -> None:
        """Apply only an already recorded channel result; callers cannot supply a fake amount."""
        self._deferred.discard(refund_id)
        with self.database.transaction() as connection:
            actor = self.auth.actor(connection, token)
            hint = connection.execute(
                select(REFUNDS).where(REFUNDS.c.id == parse_uuid(refund_id))
            ).one()
            session, order, ticket = self.locked_ticket(connection, hint.ticket_id)
            if order.buyer_user_id != str(actor.id) and not actor.can_access(Role.ADMINISTRATOR):
                raise AccessDenied("不能投递他人的退款结果。")
            self.apply_locked(connection, session, order, ticket, hint.id, actor)

    def apply_locked(self, connection, session, order, ticket, refund_id, actor=None) -> None:
        """Cancelled sessions never regain entry rights, even if ordinary refunds fail late."""
        refund = connection.execute(
            select(REFUNDS).where(REFUNDS.c.id == refund_id).with_for_update()
        ).one()
        result = connection.execute(
            select(REFUND_RESULTS).where(REFUND_RESULTS.c.refund_id == refund_id).with_for_update()
        ).first()
        case = connection.execute(
            select(REFUND_CASES).where(REFUND_CASES.c.refund_id == refund_id).with_for_update()
        ).one()
        if result is None:
            raise StateConflict("尚未记录该笔模拟退款渠道结果。")
        if (
            result.delivered_at is not None
            or refund.state == RefundState.SUCCEEDED
            or case.superseded
        ):
            return
        state = RefundState.SUCCEEDED if result.success else RefundState.FAILED
        if result.success:
            already = self.successful_total_locked(connection, ticket.id)
            if cents(already + refund.amount) > cents(ticket.paid_price):
                raise StateConflict("同张票的累计退款不能超过原实付金额。")
        connection.execute(
            REFUNDS.update()
            .where(REFUNDS.c.id == refund.id)
            .values(
                state=state,
                completed_at=self.store.now() if result.success else None,
                version=REFUNDS.c.version + 1,
            )
        )
        connection.execute(
            REFUND_RESULTS.update()
            .where(REFUND_RESULTS.c.refund_id == refund.id)
            .values(delivered_at=self.store.now())
        )
        if case.kind == "normal" and ticket.state == TicketState.REFUNDING:
            target = (
                TicketState.INVALIDATED
                if session.sales_status == SalesStatus.CANCELLED
                else TicketState.REFUNDED if result.success else TicketState.REGISTERED
            )
            connection.execute(
                TICKETS.update()
                .where(TICKETS.c.id == ticket.id)
                .values(state=target, version=TICKETS.c.version + 1)
            )
            if result.success or target == TicketState.INVALIDATED:
                self.release(connection, ticket)
            self.refresh_order(connection, order.id)
            self.audit_state(connection, actor, "refund.ticket_result", ticket, target)
        write_audit(
            connection,
            actor,
            "refund.result_applied",
            refund.id,
            object_type="refund",
            details={"state": state, "amount": str(refund.amount), "kind": case.kind},
        )
        self.store.notice(
            connection,
            order.buyer_user_id,
            order.id,
            "模拟退款结果",
            (
                f"{refund.amount:.2f}元已原路退回原支付账户。"
                if result.success
                else "模拟退款失败；普通报名恢复，取消场次票据仍失效。"
            ),
        )
        self.store.rebalance(connection, session.id)

    @system_job
    def recover(self) -> int:
        """Restart scans only durable known results, not invented external payment outcomes."""
        with self.database.transaction() as connection:
            hints = connection.execute(
                select(REFUNDS.c.id, REFUNDS.c.ticket_id)
                .join(REFUND_RESULTS, REFUND_RESULTS.c.refund_id == REFUNDS.c.id)
                .where(REFUND_RESULTS.c.delivered_at.is_(None))
            ).all()
        count = 0
        for hint in hints:
            if hint.id in self._deferred:
                continue
            with self.database.transaction() as connection:
                session, order, ticket = self.locked_ticket(connection, hint.ticket_id)
                self.apply_locked(connection, session, order, ticket, hint.id)
                count += 1
        return count

    def list(self, token: str) -> list[dict]:
        """List."""
        with self.database.transaction() as connection:
            actor = self.auth.actor(connection, token)
            statement = (
                select(
                    REFUNDS,
                    REFUND_CASES.c.kind,
                    REFUND_CASES.c.ratio,
                    PAYMENTS.c.original_account,
                    ORDERS.c.buyer_user_id,
                )
                .outerjoin(REFUND_CASES, REFUND_CASES.c.refund_id == REFUNDS.c.id)
                .join(PAYMENTS, PAYMENTS.c.id == REFUNDS.c.payment_id)
                .join(ORDERS, ORDERS.c.id == PAYMENTS.c.order_id)
            )
            if not actor.can_access(Role.ADMINISTRATOR):
                statement = statement.where(ORDERS.c.buyer_user_id == str(actor.id))
            return [
                dict(row)
                for row in connection.execute(
                    statement.order_by(REFUNDS.c.created_at.desc())
                ).mappings()
            ]
