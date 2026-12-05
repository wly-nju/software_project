"""Application transactions, audited writes and process-local login sessions."""

from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import wraps
import secrets
import re
from threading import Lock
from uuid import UUID

from sqlalchemy import Connection, Engine, text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from ticketing.domain.access import Role, User
from ticketing.infrastructure.tables import AUDIT_LOGS

CURRENT_ACTOR = ContextVar("ticketing_actor", default=None)
SYSTEM_TASK = ContextVar("ticketing_system_task", default=False)


def system_job(function):
    """Internal recovery/queue allocation is audited as system work, never as a user click."""

    @wraps(function)
    def wrapped(*args, **kwargs):
        token = SYSTEM_TASK.set(True)
        try:
            return function(*args, **kwargs)
        finally:
            SYSTEM_TASK.reset(token)

    return wrapped


class ApplicationError(RuntimeError):
    """Safe, actionable message that may be shown in the desktop."""


class AccessDenied(ApplicationError):
    """No valid login session or insufficient current authority."""


# A unit of work is intentionally a single-method context-manager interface.
class Database:  # pylint: disable=too-few-public-methods
    """An Engine opens a transaction per use case; test Connections use savepoints."""

    def __init__(self, bind: Engine | Connection) -> None:
        """Init."""
        self.bind = bind

    @contextmanager
    def transaction(self):
        """Any failed audit or business write rolls back the same transaction."""
        context_token = CURRENT_ACTOR.set(None)
        try:
            if isinstance(self.bind, Connection):
                with self.bind.begin_nested():
                    yield self.bind
            else:
                with self.bind.begin() as connection:
                    yield connection
        except AccessDenied as exc:
            self._record_denial(CURRENT_ACTOR.get(), str(exc))
            raise
        except IntegrityError as exc:
            raise ApplicationError("数据重复或关联冲突，请刷新后重试。") from exc
        except SQLAlchemyError as exc:
            raise ApplicationError("数据库操作失败，本次修改未生效，请检查连接。") from exc
        finally:
            CURRENT_ACTOR.reset(context_token)

    @contextmanager
    def request_transaction(self, request_id: str, *, kind: str = "order"):
        """Commit business data before releasing the session-scoped UUID request lock."""
        name = f"ticketing:{kind}:{parse_uuid(request_id)}"
        context_token = CURRENT_ACTOR.set(None)
        try:
            with ExitStack() as stack:
                bound = isinstance(self.bind, Connection)
                connection = (
                    self.bind
                    if bound
                    else stack.enter_context(self.bind.connect()).execution_options(
                        isolation_level="READ COMMITTED"
                    )
                )
                acquired = connection.execute(
                    text("SELECT GET_LOCK(:name, 2)"), {"name": name}
                ).scalar_one()
                if not bound:
                    connection.commit()  # Reset the snapshot; GET_LOCK survives COMMIT.
                if acquired != 1:
                    raise ApplicationError("同一请求正在处理中，请保留原请求后重试。")
                # ExitStack exits the business transaction first, then releases the lock,
                # then closes an owned connection. Bound test transactions stay uncommitted.
                stack.callback(
                    connection.execute, text("SELECT RELEASE_LOCK(:name)"), {"name": name}
                )
                stack.enter_context(connection.begin_nested() if bound else connection.begin())
                yield connection
        except AccessDenied as exc:
            self._record_denial(CURRENT_ACTOR.get(), str(exc))
            raise
        except IntegrityError as exc:
            raise ApplicationError("重复请求或业务关联冲突，请刷新后重试。") from exc
        except SQLAlchemyError as exc:
            raise ApplicationError("数据库操作失败，请保留原请求号后重试。") from exc
        finally:
            CURRENT_ACTOR.reset(context_token)

    def _record_denial(self, actor, reason):
        """The rejected business transaction has rolled back; its security fact must persist."""
        from uuid import uuid4  # pylint: disable=import-outside-toplevel

        if isinstance(self.bind, Connection):
            with self.bind.begin_nested():
                write_audit(
                    self.bind,
                    actor,
                    "security.access_denied",
                    str(uuid4()),
                    object_type="security",
                    reason=reason,
                    result="denied",
                )
        else:
            with self.bind.begin() as connection:
                write_audit(
                    connection,
                    actor,
                    "security.access_denied",
                    str(uuid4()),
                    object_type="security",
                    reason=reason,
                    result="denied",
                )


@dataclass(frozen=True)
class ActiveSession:
    """Internal scheduler view; diagnostic representations must not expose bearer tokens."""

    user_id: str
    token: str = field(repr=False)


class SessionRegistry:
    """Opaque sessions last only for this desktop process and are never logged."""

    def __init__(self) -> None:
        """Init."""
        self._entries: dict[str, str] = {}
        self._lock = Lock()

    def issue(self, user_id: str) -> str:
        """Tokens are generated by the application, never selected by a caller."""
        token = secrets.token_urlsafe(32)
        with self._lock:
            self._entries[token] = user_id
        return token

    def resolve(self, token: str) -> str:
        """A user ID or an arbitrary forged token is not a login session."""
        with self._lock:
            user_id = self._entries.get(token)
        if user_id is None:
            raise AccessDenied("请先登录，原会话可能已退出或失效。")
        return user_id

    def revoke(self, token: str) -> None:
        """Revocation immediately affects subsequent operations."""
        with self._lock:
            self._entries.pop(token, None)

    def active(self) -> tuple[ActiveSession, ...]:
        """Copy under the lock; background work must never hold it while resolving a token."""
        with self._lock:
            return tuple(ActiveSession(user_id, token) for token, user_id in self._entries.items())


@dataclass(frozen=True)
class LoginSession:
    """Never expose a password hash or a session token through repr."""

    user: User
    token: str = field(repr=False)


# Explicit keyword-only audit fields keep call sites reviewable.
# pylint: disable=too-many-arguments


def audit_value(value, key=""):
    """Redact protected fields and accidental personal IDs/tokens in free-form audit text."""
    if key.lower() in {
        "password",
        "password_hash",
        "document",
        "phone",
        "credential",
        "token",
        "raw_credential",
        "encrypted_id",
        "encrypted_phone",
    }:
        return "[已脱敏]"
    if isinstance(value, dict):
        return {name: audit_value(item, str(name)) for name, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [audit_value(item, key) for item in value]
    if (
        isinstance(value, str)
        and not key.endswith(("_id", "_key"))
        and key not in {"amount", "total_amount", "ratio", "before_ratio", "after_ratio"}
    ):
        value = re.sub(
            r"(?<![A-Za-z0-9_-])[0-9a-fA-F-]{36}\.[A-Za-z0-9_-]{43}(?![A-Za-z0-9_-])",
            "[凭证已脱敏]",
            value,
        )
        return re.sub(
            r"(?<![0-9])(?:[0-9]{17}[0-9Xx]|[0-9]{15}|1[3-9][0-9]{9})(?![0-9])",
            "[个人信息已脱敏]",
            value,
        )
    return value


def audit_role(actor, action):
    """Account kind and actual use-case role are separate when ordinary roles are combined."""
    if actor is None or SYSTEM_TASK.get():
        return "system"
    if actor.can_access(Role.ADMINISTRATOR):
        return Role.ADMINISTRATOR.value
    if action.startswith(("checkin.", "offline.")) and any(
        grant.role == Role.CHECKER for grant in actor.grants
    ):
        return Role.CHECKER.value
    if action.startswith(
        (
            "event.",
            "session.",
            "catalog.",
            "zone.",
            "seat.",
            "ticket_type.",
            "cancellation.",
            "correction.",
            "ticket.absent",
        )
    ) and any(grant.role == Role.ORGANIZER for grant in actor.grants):
        return Role.ORGANIZER.value
    return Role.PARTICIPANT.value


def write_audit(
    connection: Connection,
    actor: User | None,
    action: str,
    object_id: str,
    *,
    details: dict | None = None,
    reason: str | None = None,
    result: str = "success",
    object_type: str = "event",
) -> None:
    """Use a small, caller-selected payload; do not pass credentials to this function."""
    connection.execute(
        AUDIT_LOGS.insert().values(
            actor_user_id=str(actor.id) if actor and not SYSTEM_TASK.get() else None,
            actor_role=audit_role(actor, action),
            action=action,
            object_type=object_type,
            object_id=object_id,
            before_after=audit_value(
                {
                    "source_ip": "127.0.0.1",
                    **(details or {}),
                    **({"subject_user_id": str(actor.id)} if actor and SYSTEM_TASK.get() else {}),
                }
            ),
            result=result,
            reason=audit_value(reason),
        )
    )


# pylint: enable=too-many-arguments


def parse_uuid(value: str) -> str:
    """Normalize external IDs before using them in lookups or log keys."""
    try:
        return str(UUID(value))
    except (ValueError, TypeError, AttributeError) as exc:
        raise ApplicationError("记录编号格式不正确。") from exc
