"""Private messages, distinct reminder subscriptions and simulated durable push delivery."""

from datetime import timedelta
from uuid import uuid4

from sqlalchemy import func, select

from ticketing.application.context import AccessDenied, parse_uuid, write_audit
from ticketing.application.context import system_job
from ticketing.application.workflow import TicketWorkflow
from ticketing.domain.catalog import EventStatus, SalesStatus
from ticketing.domain.common import StateConflict
from ticketing.infrastructure.tables import EVENTS, NOTIFICATIONS, SESSIONS
from ticketing.infrastructure.tables.workflows import NOTIFICATION_DELIVERIES, REMINDERS


class NotificationService(TicketWorkflow):
    """Business notices already exist on commit; simulated external failure cannot lose them."""

    def subscribe(self, token: str, event_id: str, active: bool = True) -> str:
        """Subscribe."""
        with self.database.transaction() as connection:
            actor = self.store.participant(connection, token)
            event = connection.execute(
                select(EVENTS).where(EVENTS.c.id == parse_uuid(event_id)).with_for_update()
            ).first()
            if event is None or event.status != EventStatus.PUBLISHED:
                raise StateConflict("该活动尚未公开。")
            opens = connection.execute(
                select(func.min(SESSIONS.c.sales_opens_at)).where(
                    SESSIONS.c.event_id == event.id,
                    SESSIONS.c.sales_status != SalesStatus.CANCELLED,
                )
            ).scalar_one_or_none()
            if active and (opens is None or opens <= self.store.now()):
                raise StateConflict("仅开售前可预约开售提醒；提醒不占票额，也不是候补。")
            previous = connection.execute(
                select(REMINDERS)
                .where(REMINDERS.c.user_id == str(actor.id), REMINDERS.c.event_id == event.id)
                .with_for_update()
            ).first()
            if previous:
                if previous.active == active:
                    return previous.id
                connection.execute(
                    REMINDERS.update()
                    .where(REMINDERS.c.id == previous.id)
                    .values(active=active, notified_at=None if active else previous.notified_at)
                )
                reminder_id = previous.id
            else:
                reminder_id = str(uuid4())
                connection.execute(
                    REMINDERS.insert().values(
                        id=reminder_id, user_id=str(actor.id), event_id=event.id, active=active
                    )
                )
            write_audit(
                connection,
                actor,
                "reminder.subscribed" if active else "reminder.unsubscribed",
                reminder_id,
                object_type="reminder",
                details={"event_id": event.id},
            )
            return reminder_id

    def reminders(self, token: str) -> list[dict]:
        """Reminders."""
        with self.database.transaction() as connection:
            actor = self.auth.actor(connection, token)
            return [
                dict(row)
                for row in connection.execute(
                    select(REMINDERS, EVENTS.c.name)
                    .join(EVENTS, EVENTS.c.id == REMINDERS.c.event_id)
                    .where(REMINDERS.c.user_id == str(actor.id))
                    .order_by(REMINDERS.c.created_at.desc())
                ).mappings()
            ]

    def messages(self, token: str) -> list[dict]:
        """Messages."""
        with self.database.transaction() as connection:
            actor = self.auth.actor(connection, token)
            return [
                dict(row)
                for row in connection.execute(
                    select(
                        NOTIFICATIONS,
                        NOTIFICATION_DELIVERIES.c.state.label("push_state"),
                        NOTIFICATION_DELIVERIES.c.attempts,
                    )
                    .outerjoin(
                        NOTIFICATION_DELIVERIES,
                        NOTIFICATION_DELIVERIES.c.notification_id == NOTIFICATIONS.c.id,
                    )
                    .where(NOTIFICATIONS.c.recipient_user_id == str(actor.id))
                    .order_by(NOTIFICATIONS.c.created_at.desc())
                    .limit(1000)
                ).mappings()
            ]

    def mark_read(self, token: str, notification_id: str) -> None:
        """Mark read."""
        with self.database.transaction() as connection:
            actor = self.auth.actor(connection, token)
            row = connection.execute(
                select(NOTIFICATIONS)
                .where(NOTIFICATIONS.c.id == parse_uuid(notification_id))
                .with_for_update()
            ).first()
            if row is None or row.recipient_user_id != str(actor.id):
                raise AccessDenied("不能操作他人的站内消息。")
            connection.execute(
                NOTIFICATIONS.update().where(NOTIFICATIONS.c.id == row.id).values(is_read=True)
            )

    def simulate_push(self, token: str, notification_id: str, *, success: bool) -> None:
        """Simulate push."""
        with self.database.transaction() as connection:
            actor = self.auth.actor(connection, token)
            row = connection.execute(
                select(NOTIFICATIONS).where(NOTIFICATIONS.c.id == parse_uuid(notification_id))
            ).first()
            if row is None or row.recipient_user_id != str(actor.id):
                raise AccessDenied("不能处理他人的模拟通知。")
            connection.execute(
                NOTIFICATION_DELIVERIES.update()
                .where(NOTIFICATION_DELIVERIES.c.notification_id == row.id)
                .values(
                    simulated_failure=not success, state="pending", next_attempt_at=self.store.now()
                )
            )
            self._deliver(connection, row.id)

    def _deliver(self, connection, notification_id: str) -> None:
        """Deliver."""
        row = connection.execute(
            select(NOTIFICATION_DELIVERIES)
            .where(NOTIFICATION_DELIVERIES.c.notification_id == notification_id)
            .with_for_update()
        ).one()
        if row.state == "succeeded" or row.next_attempt_at > self.store.now():
            return
        attempts = row.attempts + 1
        state = "failed" if row.simulated_failure else "succeeded"
        connection.execute(
            NOTIFICATION_DELIVERIES.update()
            .where(NOTIFICATION_DELIVERIES.c.notification_id == row.notification_id)
            .values(
                state=state,
                attempts=attempts,
                next_attempt_at=self.store.now()
                + timedelta(seconds=min(60, 2 ** min(attempts, 6))),
            )
        )
        write_audit(
            connection,
            None,
            "notification.simulated_push",
            row.notification_id,
            object_type="notification",
            details={"state": state, "attempt": attempts},
        )

    @system_job
    def maintain(self) -> int:
        """Maintain."""
        with self.database.transaction() as connection:
            candidates = (
                connection.execute(
                    select(REMINDERS.c.id).where(
                        REMINDERS.c.active.is_(True), REMINDERS.c.notified_at.is_(None)
                    )
                )
                .scalars()
                .all()
            )
        count = 0
        for reminder_id in candidates:
            with self.database.transaction() as connection:
                reminder = connection.execute(
                    select(REMINDERS).where(REMINDERS.c.id == reminder_id).with_for_update()
                ).one()
                if not reminder.active or reminder.notified_at:
                    continue
                event = connection.execute(
                    select(EVENTS).where(EVENTS.c.id == reminder.event_id)
                ).one()
                opens = connection.execute(
                    select(func.min(SESSIONS.c.sales_opens_at)).where(
                        SESSIONS.c.event_id == event.id,
                        SESSIONS.c.sales_status != SalesStatus.CANCELLED,
                    )
                ).scalar_one_or_none()
                if event.status == EventStatus.PUBLISHED and opens and opens <= self.store.now():
                    self.store.notice(
                        connection,
                        reminder.user_id,
                        event.id,
                        "订阅活动已开售",
                        event.name + "；提醒不保留名额，请按当前状态报名。",
                    )
                    connection.execute(
                        REMINDERS.update()
                        .where(REMINDERS.c.id == reminder.id)
                        .values(notified_at=self.store.now())
                    )
                    write_audit(
                        connection, None, "reminder.notified", reminder.id, object_type="reminder"
                    )
                    count += 1
        with self.database.transaction() as connection:
            ids = (
                connection.execute(
                    select(NOTIFICATION_DELIVERIES.c.notification_id).where(
                        NOTIFICATION_DELIVERIES.c.state != "succeeded",
                        NOTIFICATION_DELIVERIES.c.next_attempt_at <= self.store.now(),
                    )
                )
                .scalars()
                .all()
            )
        for notification_id in ids:
            with self.database.transaction() as connection:
                self._deliver(connection, notification_id)
        return count + len(ids)
