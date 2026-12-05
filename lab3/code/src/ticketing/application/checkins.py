"""Online check-in, durable offline facts, absence recognition and approved corrections."""

from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from uuid import UUID, uuid4

from sqlalchemy import select

from ticketing.application.context import AccessDenied, ApplicationError, parse_uuid, write_audit
from ticketing.application.transfers import TransferService
from ticketing.application.context import system_job
from ticketing.application.workflow import TicketWorkflow
from ticketing.domain.access import Role
from ticketing.domain.catalog import SalesStatus
from ticketing.domain.common import StateConflict, require_aware
from ticketing.domain.orders import TicketState
from ticketing.infrastructure.privacy import credential_digest
from ticketing.infrastructure.tables import (
    CREDENTIALS,
    IDENTITIES,
    SESSION_SEATS,
    SESSIONS,
    TICKETS,
    TICKET_TYPES,
)
from ticketing.infrastructure.tables.workflows import (
    ABSENCES,
    CHECKINS,
    CORRECTIONS,
    OFFLINE_BUNDLES,
    OFFLINE_EVENTS,
)


class CheckinService(TicketWorkflow):
    """Checker responses intentionally omit identity documents, phones and raw credentials."""

    @staticmethod
    def can_check(actor, session_id: str) -> bool:
        """Role grants are reloaded by AuthService on every online use case."""
        return actor.can_access(Role.ADMINISTRATOR) or actor.can_access(
            Role.CHECKER, session_id=UUID(session_id)
        )

    def sessions(self, token: str) -> list[dict]:
        """An ordinary participant does not gain checker scope by guessing a session ID."""
        with self.database.transaction() as connection:
            actor = self.auth.actor(connection, token)
            return [
                dict(row)
                for row in connection.execute(select(SESSIONS)).mappings()
                if self.can_check(actor, row["id"])
            ]

    @staticmethod
    def in_window(session, occurred_at: datetime) -> bool:
        """In window."""
        return (
            session.starts_at - timedelta(minutes=60)
            <= occurred_at
            < session.starts_at + timedelta(minutes=30)
        )

    def scan(self, token: str, session_id: str, raw_credential: str) -> dict:
        """Repeated current credentials return the first fact, never a second admission."""
        if not raw_credential or len(raw_credential) > 512:
            raise ApplicationError("请扫描或粘贴有效二维码中的检票凭证。")
        digest = credential_digest(raw_credential.strip())
        with self.database.transaction() as connection:
            actor = self.auth.actor(connection, token)
            session = self.store.lock_session(connection, parse_uuid(session_id))
            if not self.can_check(actor, session.id):
                raise AccessDenied("未获得该场次的检票权限。")
            credential = connection.execute(
                select(CREDENTIALS).where(
                    CREDENTIALS.c.token_digest == digest, CREDENTIALS.c.revoked_at.is_(None)
                )
            ).first()
            if credential is None:
                raise StateConflict("凭证无效或已永久撤销，请使用当前持票人的新凭证。")
            ticket_session = connection.execute(
                select(TICKETS.c.session_id).where(TICKETS.c.id == credential.ticket_id)
            ).scalar_one()
            if ticket_session != session.id:
                raise StateConflict("票据不属于当前场次。")
            _, _, ticket = self.locked_ticket(connection, credential.ticket_id)
            TransferService(self.store).expire_locked(connection, ticket.id)
            ticket = connection.execute(
                select(TICKETS).where(TICKETS.c.id == ticket.id).with_for_update()
            ).one()
            if ticket.session_id != session.id or session.sales_status == SalesStatus.CANCELLED:
                raise StateConflict("场次不匹配或已取消，禁止入场。")
            if ticket.transfer_locked:
                raise StateConflict("票据转赠待接收期间禁止检票。")
            first = connection.execute(
                select(CHECKINS)
                .where(CHECKINS.c.ticket_id == ticket.id, CHECKINS.c.effective.is_(True))
                .with_for_update()
            ).first()
            if first:
                return self.safe_result(connection, ticket, first, duplicate=True)
            if ticket.state != TicketState.REGISTERED or not self.in_window(
                session, self.store.now()
            ):
                raise StateConflict("票据当前不可用，或不在开演前60分钟至开演后30分钟的检票时段。")
            record = self.record_locked(
                connection, actor, ticket, digest, self.store.now(), "online"
            )
            return self.safe_result(connection, ticket, record, duplicate=False)

    def record_locked(self, connection, actor, ticket, digest, occurred_at, origin):
        """Record locked."""
        record_id = str(uuid4())
        connection.execute(
            CHECKINS.insert().values(
                id=record_id,
                ticket_id=ticket.id,
                checker_id=str(actor.id),
                occurred_at=occurred_at,
                credential_digest=digest,
                origin=origin,
                effective=True,
            )
        )
        connection.execute(
            TICKETS.update()
            .where(TICKETS.c.id == ticket.id)
            .values(state=TicketState.CHECKED_IN, version=TICKETS.c.version + 1)
        )
        self.audit_state(connection, actor, "checkin." + origin, ticket, TicketState.CHECKED_IN)
        return connection.execute(select(CHECKINS).where(CHECKINS.c.id == record_id)).one()

    @staticmethod
    def safe_result(connection, ticket, record, *, duplicate: bool) -> dict:
        """Safe result."""
        name = connection.execute(
            select(IDENTITIES.c.display_name).where(
                IDENTITIES.c.identity_key == ticket.identity_key
            )
        ).scalar_one()
        ticket_type = connection.execute(
            select(TICKET_TYPES.c.name).where(TICKET_TYPES.c.id == ticket.ticket_type_id)
        ).scalar_one()
        seat = (
            connection.execute(
                select(SESSION_SEATS.c.label).where(SESSION_SEATS.c.id == ticket.seat_id)
            ).scalar_one_or_none()
            if ticket.seat_id
            else "无需选座"
        )
        return {
            "ticket_id": ticket.id,
            "name": name,
            "session_id": ticket.session_id,
            "ticket_type": ticket_type,
            "seat": seat,
            "valid": True,
            "duplicate": duplicate,
            "checked_at": record.occurred_at,
            "checker_id": record.checker_id,
            "checkin_id": record.id,
        }

    def mark_absent(self, token: str | None, session_id: str) -> int:
        """Manual and automatic absence both require actual session end; retain all facts."""
        with self.database.transaction() as connection:
            actor = self.auth.actor(connection, token) if token else None
            session = self.store.lock_session(connection, parse_uuid(session_id))
            if actor:
                self.manage(actor, session)
            if self.store.now() < session.ends_at:
                raise StateConflict("只有演出结束后才能标记缺席。")
            if session.sales_status == SalesStatus.CANCELLED:
                return 0
            rows = connection.execute(
                select(TICKETS)
                .where(
                    TICKETS.c.session_id == session.id,
                    TICKETS.c.state == TicketState.REGISTERED,
                    ~TICKETS.c.id.in_(
                        select(CORRECTIONS.c.ticket_id).where(
                            CORRECTIONS.c.state == "approved",
                            CORRECTIONS.c.updated_at >= session.ends_at,
                        )
                    ),
                )
                .with_for_update()
            ).all()
            for ticket in rows:
                TransferService(self.store).expire_locked(connection, ticket.id)
                connection.execute(
                    TICKETS.update()
                    .where(TICKETS.c.id == ticket.id)
                    .values(state=TicketState.ABSENT, version=TICKETS.c.version + 1)
                )
                connection.execute(
                    ABSENCES.insert().values(
                        ticket_id=ticket.id,
                        marked_at=self.store.now(),
                        actor_id=str(actor.id) if actor else None,
                    )
                )
                self.audit_state(connection, actor, "ticket.absent", ticket, TicketState.ABSENT)
            return len(rows)

    @system_job
    def mark_due(self) -> int:
        """Mark due."""
        with self.database.transaction() as connection:
            ids = (
                connection.execute(
                    select(SESSIONS.c.id).where(
                        SESSIONS.c.ends_at <= self.store.now(),
                        SESSIONS.c.sales_status != SalesStatus.CANCELLED,
                        SESSIONS.c.id.in_(
                            select(TICKETS.c.session_id).where(
                                TICKETS.c.state == TicketState.REGISTERED
                            )
                        ),
                    )
                )
                .scalars()
                .all()
            )
        return sum(self.mark_absent(None, session_id) for session_id in ids)

    def request_correction(self, token: str, ticket_id: str, reason: str) -> str:
        """Request correction."""
        if not reason.strip():
            raise ApplicationError("更正申请须填写误操作原因。")
        with self.database.transaction() as connection:
            actor = self.auth.actor(connection, token)
            session, _, ticket = self.locked_ticket(connection, ticket_id)
            self.manage(actor, session)
            if ticket.state not in {TicketState.CHECKED_IN, TicketState.ABSENT}:
                raise StateConflict("仅误检票或误缺席记录可申请恢复已报名。")
            previous = connection.execute(
                select(CORRECTIONS.c.id)
                .where(CORRECTIONS.c.ticket_id == ticket.id, CORRECTIONS.c.state == "pending")
                .with_for_update()
            ).scalar_one_or_none()
            if previous:
                return previous
            request_id = str(uuid4())
            connection.execute(
                CORRECTIONS.insert().values(
                    id=request_id,
                    ticket_id=ticket.id,
                    applicant_id=str(actor.id),
                    from_state=ticket.state,
                    reason=reason.strip(),
                )
            )
            write_audit(
                connection,
                actor,
                "correction.requested",
                request_id,
                object_type="correction",
                reason=reason.strip(),
            )
            return request_id

    def decide_correction(self, token: str, request_id: str, approve: bool, reason: str) -> None:
        """Decide correction."""
        with self.database.transaction() as connection:
            actor = self.auth.require_admin(connection, token)
            hint = connection.execute(
                select(CORRECTIONS).where(CORRECTIONS.c.id == parse_uuid(request_id))
            ).one()
            session, _, ticket = self.locked_ticket(connection, hint.ticket_id)
            request = connection.execute(
                select(CORRECTIONS).where(CORRECTIONS.c.id == hint.id).with_for_update()
            ).one()
            if request.state != "pending":
                return
            if not reason.strip():
                raise ApplicationError("审批须填写核对理由。")
            if approve:
                if (
                    session.sales_status == SalesStatus.CANCELLED
                    or ticket.state != request.from_state
                    or ticket.state not in {TicketState.CHECKED_IN, TicketState.ABSENT}
                ):
                    raise StateConflict("票据状态已改变或场次已取消，不能借更正恢复资格。")
                connection.execute(
                    CHECKINS.update()
                    .where(CHECKINS.c.ticket_id == ticket.id, CHECKINS.c.effective.is_(True))
                    .values(effective=False)
                )
                self.revoke(connection, ticket.id)
                self.store.issue_credential(connection, ticket.id)
                connection.execute(
                    TICKETS.update()
                    .where(TICKETS.c.id == ticket.id)
                    .values(state=TicketState.REGISTERED, version=TICKETS.c.version + 1)
                )
                self.audit_state(
                    connection, actor, "ticket.corrected", ticket, TicketState.REGISTERED
                )
            connection.execute(
                CORRECTIONS.update()
                .where(CORRECTIONS.c.id == request.id)
                .values(
                    state="approved" if approve else "rejected",
                    reviewer_id=str(actor.id),
                    review_reason=reason,
                )
            )
            connection.execute(
                CORRECTIONS.update()
                .where(CORRECTIONS.c.id == request.id)
                .values(updated_at=self.store.now())
            )
            write_audit(
                connection,
                actor,
                "correction.decided",
                request.id,
                object_type="correction",
                reason=reason,
                details={"approved": approve},
            )

    def download(self, token: str, session_id: str) -> bytes:
        """An explicit encrypted cache, usable for scanning only in the included check-in window."""
        with self.database.transaction() as connection:
            actor = self.auth.actor(connection, token)
            session = self.store.lock_session(connection, parse_uuid(session_id))
            if not self.can_check(actor, session.id):
                raise AccessDenied("没有该场次离线资料下载权限。")
            if session.sales_status == SalesStatus.CANCELLED:
                raise StateConflict("取消场次不提供有效离线名单。")
            entries = []
            for row in connection.execute(
                select(
                    TICKETS,
                    CREDENTIALS.c.token_digest,
                    IDENTITIES.c.display_name,
                    TICKET_TYPES.c.name.label("type_name"),
                )
                .join(CREDENTIALS, CREDENTIALS.c.ticket_id == TICKETS.c.id)
                .join(IDENTITIES, IDENTITIES.c.identity_key == TICKETS.c.identity_key)
                .join(TICKET_TYPES, TICKET_TYPES.c.id == TICKETS.c.ticket_type_id)
                .where(
                    TICKETS.c.session_id == session.id,
                    TICKETS.c.state == TicketState.REGISTERED,
                    TICKETS.c.transfer_locked.is_(False),
                    CREDENTIALS.c.revoked_at.is_(None),
                )
            ).mappings():
                entries.append(
                    {
                        "ticket_id": row["id"],
                        "digest": row["token_digest"],
                        "name": row["display_name"],
                        "type": row["type_name"],
                        "seat": row["rule_snapshot"].get("seat_label", "无需选座"),
                    }
                )
            bundle_id = str(uuid4())
            expires = session.ends_at + timedelta(hours=24)
            payload = {
                "id": bundle_id,
                "checker_id": str(actor.id),
                "session_id": session.id,
                "session_label": session.city
                + " / "
                + session.venue
                + " / "
                + session.starts_at.astimezone(timezone(timedelta(hours=8))).strftime(
                    "%Y-%m-%d %H:%M"
                ),
                "downloaded_at": self.store.now().isoformat(),
                "expires_at": expires.isoformat(),
                "check_opens": (session.starts_at - timedelta(minutes=60)).isoformat(),
                "check_closes": (session.starts_at + timedelta(minutes=30)).isoformat(),
                "entries": entries,
            }
            text = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            connection.execute(
                OFFLINE_BUNDLES.insert().values(
                    id=bundle_id,
                    checker_id=str(actor.id),
                    session_id=session.id,
                    expires_at=expires,
                    payload_digest=sha256(text.encode()).hexdigest(),
                )
            )
            write_audit(
                connection,
                actor,
                "offline.downloaded",
                bundle_id,
                object_type="offline",
                details={"session_id": session.id, "tickets": len(entries)},
            )
            return self.store.privacy.encrypt(text)

    def sync(self, token: str, encrypted_bundle: bytes, events: list[dict]) -> list[dict]:
        """Each event commits independently; an interrupted upload can repeat all event IDs."""
        text = self.store.privacy.decrypt(encrypted_bundle)
        bundle = json.loads(text)
        outcomes = []
        for event in events:
            with self.database.transaction() as connection:
                actor = self.auth.actor(connection, token)
                stored = connection.execute(
                    select(OFFLINE_BUNDLES).where(OFFLINE_BUNDLES.c.id == parse_uuid(bundle["id"]))
                ).one()
                if (
                    stored.checker_id != str(actor.id)
                    or stored.payload_digest != sha256(text.encode()).hexdigest()
                ):
                    raise AccessDenied("离线资料不属于当前账号或内容已改变。")
                outcomes.append(self._sync_one(connection, actor, stored, bundle, event))
        return outcomes

    def _sync_one(self, connection, actor, stored, bundle, event) -> dict:
        """Sync one."""
        event_id = parse_uuid(event["id"])
        occurred = datetime.fromisoformat(event["occurred_at"])
        require_aware(occurred)
        session = self.store.lock_session(connection, stored.session_id)
        previous = connection.execute(
            select(OFFLINE_EVENTS)
            .where(OFFLINE_EVENTS.c.device_event_id == event_id)
            .with_for_update()
        ).first()
        digest = event["digest"]
        if not isinstance(digest, str) or len(digest) != 64:
            raise ApplicationError("离线事件凭证摘要格式错误。")
        if previous:
            if (
                previous.bundle_id != stored.id
                or previous.credential_digest != digest
                or previous.occurred_at != occurred
            ):
                raise StateConflict("设备事件号已绑定不同内容。")
            return {"id": event_id, "state": previous.state, "reason": previous.reason}
        item = next((row for row in bundle["entries"] if row["digest"] == digest), None)
        ticket = None
        reason = ""
        if item:
            _, _, ticket = self.locked_ticket(connection, item["ticket_id"])
            current = connection.execute(
                select(CREDENTIALS).where(
                    CREDENTIALS.c.ticket_id == ticket.id,
                    CREDENTIALS.c.token_digest == digest,
                    CREDENTIALS.c.revoked_at.is_(None),
                )
            ).first()
            effective = connection.execute(
                select(CHECKINS.c.id).where(
                    CHECKINS.c.ticket_id == ticket.id, CHECKINS.c.effective.is_(True)
                )
            ).first()
            if not self.can_check(actor, session.id):
                reason = "授权已撤销，保留离线事实供管理员复核。"
            elif session.sales_status == SalesStatus.CANCELLED:
                reason = "场次已取消，不恢复任何入场资格。"
            elif not current or ticket.transfer_locked:
                reason = "凭证已撤销、替换或转赠锁定。"
            elif effective or ticket.state == TicketState.CHECKED_IN:
                reason = "其他设备或在线已经核销，可能重复放行。"
            elif ticket.state not in {TicketState.REGISTERED, TicketState.ABSENT}:
                reason = "当前票据状态不允许核销。"
        else:
            reason = "离线凭证不在已签发的本机资料内。"
        if not (
            datetime.fromisoformat(bundle["downloaded_at"]) <= occurred <= self.store.now()
            and datetime.fromisoformat(bundle["check_opens"])
            <= occurred
            < datetime.fromisoformat(bundle["check_closes"])
            and self.in_window(session, occurred)
        ):
            reason = "离线发生时间不在授权检票时段内或资料下载之前。"
        if self.store.now() > stored.expires_at:
            reason = "超过离线资料恢复同步期限，转管理员复核。"
        state = "anomaly" if reason else "accepted"
        if not reason:
            self.record_locked(connection, actor, ticket, digest, occurred, "offline")
        connection.execute(
            OFFLINE_EVENTS.insert().values(
                id=str(uuid4()),
                device_event_id=event_id,
                bundle_id=stored.id,
                ticket_id=ticket.id if ticket else None,
                credential_digest=digest,
                occurred_at=occurred,
                state=state,
                reason=reason,
            )
        )
        write_audit(
            connection,
            actor,
            "offline.synced",
            event_id,
            object_type="offline",
            details={"state": state, "reason": reason, "session_id": session.id},
        )
        return {"id": event_id, "state": state, "reason": reason}

    def review_offline(self, token: str, event_id: str, reason: str) -> None:
        """Review annotates the historical fact; it never revives cancelled entry rights."""
        if not reason.strip():
            raise ApplicationError("复核须填写具体结论。")
        with self.database.transaction() as connection:
            actor = self.auth.require_admin(connection, token)
            row = connection.execute(
                select(OFFLINE_EVENTS)
                .where(OFFLINE_EVENTS.c.id == parse_uuid(event_id))
                .with_for_update()
            ).one()
            if row.state not in {"anomaly", "reviewed"}:
                raise StateConflict("该记录不是待复核异常。")
            connection.execute(
                OFFLINE_EVENTS.update()
                .where(OFFLINE_EVENTS.c.id == row.id)
                .values(state="reviewed", review_reason=reason, reviewer_id=str(actor.id))
            )
            write_audit(
                connection, actor, "offline.reviewed", row.id, object_type="offline", reason=reason
            )
