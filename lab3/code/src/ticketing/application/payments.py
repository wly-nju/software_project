"""Durable simulated provider results, idempotent delivery and once-only anomaly refunds."""

from dataclasses import dataclass
from uuid import uuid4

from sqlalchemy import select

from ticketing.application.context import AccessDenied, ApplicationError, parse_uuid, write_audit
from ticketing.application.context import system_job
from ticketing.application.ticket_store import TicketStore
from ticketing.domain.access import Role
from ticketing.domain.catalog import SalesStatus
from ticketing.domain.common import StateConflict
from ticketing.domain.orders import OrderState, PaymentState, TicketState
from ticketing.infrastructure.tables import (
    ORDERS,
    PAYMENT_RESULTS,
    PAYMENTS,
    REFUNDS,
    TICKETS,
)
from ticketing.infrastructure.tables.processing import RefundState


@dataclass(frozen=True)
class PaymentRequest:
    """The simulated provider, not a caller-supplied paidAt/amount, records the result."""

    request_id: str
    order_id: str
    choice: PaymentState
    defer_result: bool = False


class PaymentService:
    """Provider recording and result application are separate short transactions."""

    def __init__(self, store: TicketStore) -> None:
        """Init."""
        self.store = store
        self.auth, self.database = store.auth, store.database
        self._deferred: set[str] = set()

    def simulate(self, token: str, request: PaymentRequest) -> str:
        """Failed/cancelled attempts retain the original deadline; retries use a new request."""
        if request.choice not in {
            PaymentState.SUCCEEDED,
            PaymentState.FAILED,
            PaymentState.CANCELLED,
        }:
            raise ApplicationError("请选择模拟成功、失败或取消支付。")
        request_id, order_id = parse_uuid(request.request_id), parse_uuid(request.order_id)
        expired = False
        payment_id = ""
        with self.database.request_transaction(request_id, kind="payment") as connection:
            actor = self.store.participant(connection, token)
            previous = connection.execute(
                select(PAYMENT_RESULTS, PAYMENTS.c.order_id, PAYMENTS.c.original_account)
                .join(PAYMENTS, PAYMENTS.c.id == PAYMENT_RESULTS.c.payment_id)
                .where(PAYMENT_RESULTS.c.request_id == request_id)
            ).first()
            if previous:
                if (
                    previous.order_id != order_id
                    or previous.expected_state != request.choice
                    or previous.original_account != "SIM-USER:" + str(actor.id)
                ):
                    raise AccessDenied("该支付请求号已绑定不同账号、订单或结果。")
                payment_id = previous.payment_id
            else:
                _, order = self.store.lock_order(connection, order_id)
                if order.buyer_user_id != str(actor.id):
                    raise AccessDenied("只能支付本人购买的订单。")
                now = self.store.now()
                expired = self.store.expire_locked(connection, order, now)
                if not expired:
                    if order.state != OrderState.PENDING_PAYMENT or order.total_amount <= 0:
                        raise StateConflict("订单当前没有可支付的收费子票。")
                    payment_id = str(uuid4())
                    connection.execute(
                        PAYMENTS.insert().values(
                            id=payment_id,
                            order_id=order.id,
                            provider_transaction_id="SIM-" + uuid4().hex,
                            original_account="SIM-USER:" + str(actor.id),
                            amount=order.total_amount,
                            state=PaymentState.PENDING,
                            paid_at=now if request.choice == PaymentState.SUCCEEDED else None,
                        )
                    )
                    connection.execute(
                        PAYMENT_RESULTS.insert().values(
                            payment_id=payment_id,
                            request_id=request_id,
                            expected_state=request.choice,
                            recorded_at=now,
                        )
                    )
                    write_audit(
                        connection,
                        actor,
                        "payment.simulated",
                        payment_id,
                        object_type="payment",
                        details={"order_id": order.id, "expected_result": request.choice},
                    )
        if expired:
            raise StateConflict("订单已到支付截止时间，收费票占位已释放；不能继续付款。")
        if request.defer_result:
            self._deferred.add(payment_id)
        if not request.defer_result:
            self.deliver(token, payment_id)
        return payment_id

    def deliver(self, token: str, payment_id: str, *, refund_success: bool = True) -> str:
        """Repeat delivery returns the original result, without reissuing or recharging."""
        payment_id = parse_uuid(payment_id)
        self._deferred.discard(payment_id)
        anomaly = False
        with self.database.transaction() as connection:
            actor = self.store.participant(connection, token)
            hint = connection.execute(
                select(PAYMENTS.c.order_id).where(PAYMENTS.c.id == payment_id)
            ).first()
            if hint is None:
                raise ApplicationError("支付流水不存在。")
            session, order = self.store.lock_order(connection, hint.order_id)
            if order.buyer_user_id != str(actor.id):
                raise AccessDenied("不能处理其他购买人的支付回调。")
            payment = connection.execute(
                select(PAYMENTS).where(PAYMENTS.c.id == payment_id).with_for_update()
            ).one()
            result = connection.execute(
                select(PAYMENT_RESULTS)
                .where(PAYMENT_RESULTS.c.payment_id == payment_id)
                .with_for_update()
            ).first()
            if result is None:
                raise ApplicationError("缺少已记录的模拟渠道结果。")
            if result.delivered_at is not None:
                return payment_id
            now = self.store.now()
            pending = [
                item.id
                for item in self.store.tickets(connection, order.id, lock=True)
                if item.state == TicketState.PENDING_PAYMENT
            ]
            if result.expected_state == PaymentState.SUCCEEDED:
                if self._can_confirm(order, payment, session, pending):
                    self._confirm(connection, order, pending)
                    target = PaymentState.SUCCEEDED
                    self.store.notice(
                        connection,
                        order.buyer_user_id,
                        order.id,
                        "模拟支付成功",
                        "收费票已报名，原占位不重复增加。",
                    )
                else:
                    self.store.expire_locked(connection, order, now)
                    target, anomaly = PaymentState.LATE_SUCCESS, True
                    connection.execute(
                        REFUNDS.insert().values(
                            refund_key="anomaly:" + payment_id,
                            payment_id=payment_id,
                            amount=payment.amount,
                            state=RefundState.PENDING,
                            reason="关闭后或重复成功的模拟支付，全额原路异常退款，不恢复票据。",
                        )
                    )
                    self.store.notice(
                        connection,
                        order.buyer_user_id,
                        order.id,
                        "异常支付待退款",
                        "原票不恢复，已建立同笔支付唯一的全额模拟退款记录。",
                    )
            else:
                target = result.expected_state
                self.store.expire_locked(connection, order, now)
                self.store.notice(
                    connection,
                    order.buyer_user_id,
                    order.id,
                    "模拟支付未完成",
                    "失败或取消不会延长支付期限；未到期可继续原订单。",
                )
            connection.execute(
                PAYMENTS.update()
                .where(PAYMENTS.c.id == payment_id)
                .values(state=target, version=PAYMENTS.c.version + 1)
            )
            connection.execute(
                PAYMENT_RESULTS.update()
                .where(PAYMENT_RESULTS.c.payment_id == payment_id)
                .values(delivered_at=now)
            )
            write_audit(
                connection,
                actor,
                "payment.result_applied",
                payment_id,
                object_type="payment",
                details={"order_id": order.id, "state": target},
            )
        # No simulated channel operation is performed while the payment transaction is held.
        # A crash here leaves a durable pending refund that can be retried explicitly.
        if anomaly:
            self.simulate_refund(token, payment_id, success=refund_success)
        return payment_id

    @staticmethod
    def _can_confirm(order, payment, session, pending) -> bool:
        """Can confirm."""
        return (
            order.state == OrderState.PENDING_PAYMENT
            and bool(pending)
            and payment.paid_at is not None
            and order.pay_deadline is not None
            and payment.paid_at < order.pay_deadline
            and session.sales_status != SalesStatus.CANCELLED
        )

    def _confirm(self, connection, order, pending) -> None:
        """Confirm."""
        connection.execute(
            TICKETS.update()
            .where(TICKETS.c.id.in_(pending))
            .values(state=TicketState.REGISTERED, version=TICKETS.c.version + 1)
        )
        for ticket_id in pending:
            self.store.issue_credential(connection, ticket_id)
        connection.execute(
            ORDERS.update()
            .where(ORDERS.c.id == order.id)
            .values(state=OrderState.CONFIRMED, version=ORDERS.c.version + 1)
        )

    def simulate_refund(self, token: str, payment_id: str, *, success: bool) -> str:
        """This handles only full anomaly refunds, never general ticket refund policy."""
        payment_id = parse_uuid(payment_id)
        with self.database.transaction() as connection:
            actor = self.auth.actor(connection, token)
            hint = connection.execute(
                select(PAYMENTS.c.order_id).where(PAYMENTS.c.id == payment_id)
            ).first()
            if hint is None:
                raise ApplicationError("支付流水不存在。")
            _, order = self.store.lock_order(connection, hint.order_id)
            if order.buyer_user_id != str(actor.id) and not actor.can_access(Role.ADMINISTRATOR):
                raise AccessDenied("不能处理他人的异常退款。")
            refund = connection.execute(
                select(REFUNDS)
                .where(REFUNDS.c.refund_key == "anomaly:" + payment_id)
                .with_for_update()
            ).first()
            if refund is None:
                raise ApplicationError("该笔支付没有异常退款记录。")
            if refund.state == RefundState.SUCCEEDED:
                return refund.id
            state = RefundState.SUCCEEDED if success else RefundState.FAILED
            connection.execute(
                REFUNDS.update()
                .where(REFUNDS.c.id == refund.id)
                .values(
                    state=state,
                    completed_at=self.store.now() if success else None,
                    version=REFUNDS.c.version + 1,
                )
            )
            write_audit(
                connection,
                actor,
                "refund.anomaly_result",
                refund.id,
                object_type="refund",
                details={"payment_id": payment_id, "amount": str(refund.amount), "state": state},
            )
            self.store.notice(
                connection,
                order.buyer_user_id,
                order.id,
                "模拟异常退款结果",
                (
                    "已原路全额退回原模拟支付账户。"
                    if success
                    else "退款模拟失败，可重试同一笔记录；不恢复票据。"
                ),
            )
            return refund.id

    def check_expiry(self, token: str, order_id: str) -> bool:
        """A user may request a check, but cannot invent an earlier/later server time."""
        with self.database.transaction() as connection:
            actor = self.auth.actor(connection, token)
            _, order = self.store.lock_order(connection, parse_uuid(order_id))
            if order.buyer_user_id != str(actor.id) and not actor.can_access(Role.ADMINISTRATOR):
                raise AccessDenied("没有该订单的操作权限。")
            return self.store.expire_locked(connection, order, self.store.now())

    @system_job
    def expire_due(self, session_id: str | None = None) -> int:
        """Internal worker recovers all overdue pending orders, including after restart."""
        with self.database.transaction() as connection:
            statement = select(ORDERS.c.id).where(
                ORDERS.c.state == OrderState.PENDING_PAYMENT,
                ORDERS.c.pay_deadline <= self.store.now(),
            )
            if session_id is not None:
                statement = statement.where(ORDERS.c.session_id == parse_uuid(session_id))
            candidates = (
                connection.execute(statement.order_by(ORDERS.c.session_id, ORDERS.c.id))
                .scalars()
                .all()
            )
        count = 0
        for order_id in candidates:
            with self.database.transaction() as connection:
                _, order = self.store.lock_order(connection, order_id)
                count += self.store.expire_locked(connection, order, self.store.now())
        return count

    @system_job
    def recover(self) -> int:
        """Replay durable provider facts after restart, using internal non-exported sessions."""
        with self.database.transaction() as connection:
            hints = connection.execute(
                select(PAYMENTS.c.id, ORDERS.c.buyer_user_id)
                .join(PAYMENT_RESULTS, PAYMENT_RESULTS.c.payment_id == PAYMENTS.c.id)
                .join(ORDERS, ORDERS.c.id == PAYMENTS.c.order_id)
                .where(PAYMENT_RESULTS.c.delivered_at.is_(None))
            ).all()
            anomalies = connection.execute(
                select(PAYMENTS.c.id, ORDERS.c.buyer_user_id)
                .join(REFUNDS, REFUNDS.c.payment_id == PAYMENTS.c.id)
                .join(ORDERS, ORDERS.c.id == PAYMENTS.c.order_id)
                .where(REFUNDS.c.ticket_id.is_(None), REFUNDS.c.state == RefundState.PENDING)
            ).all()
        hints = [hint for hint in hints if hint.id not in self._deferred]
        for hint in hints + anomalies:
            token = self.auth.registry.issue(hint.buyer_user_id)
            try:
                if hint in hints:
                    self.deliver(token, hint.id)
                else:
                    self.simulate_refund(token, hint.id, success=True)
            finally:
                self.auth.registry.revoke(token)
        return len(hints) + len(anomalies)
