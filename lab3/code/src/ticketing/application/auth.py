"""Registration, password/simulated login and current scoped authorization."""

import secrets
from uuid import UUID, uuid4

from sqlalchemy import func, select

from ticketing.application.context import (
    AccessDenied,
    ApplicationError,
    CURRENT_ACTOR,
    Database,
    LoginSession,
    SessionRegistry,
    write_audit,
)
from ticketing.domain.access import AccountKind, Role, RoleGrant, User
from ticketing.infrastructure.passwords import hash_password, verify_password
from ticketing.infrastructure.schema import SCHEMA_REVISIONS, SCHEMA_VERSION
from ticketing.infrastructure.tables import ROLE_GRANTS, USERS


def validate_username(username: str) -> str:
    """Keep the storage limit explicit; account names remain case-sensitive."""
    username = username.strip()
    if not username or len(username) > 191:
        raise ApplicationError("账号不可为空，且不可超过191个字符。")
    return username


class AuthService:
    """Every protected use case reloads the account and grants from the database."""

    def __init__(self, database: Database, registry: SessionRegistry | None = None) -> None:
        """Init."""
        self.database = database
        self.registry = registry or SessionRegistry()
        self._dummy_hash = hash_password(secrets.token_urlsafe(24))

    def actor(self, connection, token: str, *, lock: bool = False) -> User:
        """Do not trust roles or account IDs supplied by a desktop form."""
        user_id = self.registry.resolve(token)
        statement = select(USERS).where(USERS.c.id == user_id)
        if lock:
            statement = statement.with_for_update()
        row = connection.execute(statement).first()
        if row is None:
            raise AccessDenied("登录账号已不可用，请重新登录。")
        grants = connection.execute(
            select(ROLE_GRANTS).where(ROLE_GRANTS.c.user_id == user_id)
        ).all()
        actor = User(
            UUID(row.id),
            row.username,
            row.account_kind,
            tuple(
                RoleGrant(
                    UUID(grant.user_id),
                    grant.role,
                    UUID(grant.event_id) if grant.event_id else None,
                    UUID(grant.session_id) if grant.session_id else None,
                )
                for grant in grants
            ),
        )
        CURRENT_ACTOR.set(actor)
        return actor

    def require_admin(self, connection, token: str) -> User:
        """Administrators operate through their distinct administrative role."""
        actor = self.actor(connection, token, lock=True)
        if not actor.can_access(Role.ADMINISTRATOR):
            raise AccessDenied("此操作仅平台管理员可执行。")
        return actor

    def register(self, username: str, password: str) -> str:
        """Public registration can only create an ordinary account."""
        username = validate_username(username)
        password_hash = hash_password(password)
        user_id = str(uuid4())
        with self.database.transaction() as connection:
            if connection.execute(select(USERS.c.id).where(USERS.c.username == username)).first():
                raise ApplicationError("账号已存在，请选择其他账号或直接登录。")
            connection.execute(
                USERS.insert().values(
                    id=user_id,
                    username=username,
                    password_hash=password_hash,
                    account_kind=AccountKind.ORDINARY,
                )
            )
            write_audit(
                connection,
                None,
                "account.registered",
                user_id,
                object_type="user",
                details={"username": username},
            )
        return user_id

    def login(self, username: str, password: str) -> LoginSession:
        """Unknown accounts and wrong passwords have the same public failure message."""
        username = validate_username(username)
        user_id = None
        with self.database.transaction() as connection:
            row = connection.execute(select(USERS).where(USERS.c.username == username)).first()
            verified = verify_password(password, row.password_hash if row else self._dummy_hash)
            if row is not None and verified:
                user_id = row.id
            write_audit(
                connection,
                None,
                "auth.password_login",
                user_id or str(uuid4()),
                object_type="user",
                details={"username": username},
                result="success" if user_id else "denied",
            )
        if user_id is None:
            raise AccessDenied("账号或密码不正确。")
        return self._issue(user_id)

    def simulated_wechat_login(self) -> LoginSession:
        """Create a new demo ordinary account; never impersonate an existing account."""
        user_id = str(uuid4())
        username = "wx_demo_" + uuid4().hex[:12]
        password_hash = hash_password(secrets.token_urlsafe(32))
        with self.database.transaction() as connection:
            connection.execute(
                USERS.insert().values(
                    id=user_id,
                    username=username,
                    password_hash=password_hash,
                    account_kind=AccountKind.ORDINARY,
                )
            )
            write_audit(
                connection,
                None,
                "auth.simulated_wechat",
                user_id,
                object_type="user",
                details={"username": username, "simulated": True},
            )
        return self._issue(user_id)

    def _issue(self, user_id: str) -> LoginSession:
        """Issue."""
        token = self.registry.issue(user_id)
        try:
            with self.database.transaction() as connection:
                user = self.actor(connection, token)
            return LoginSession(user, token)
        except Exception:
            self.registry.revoke(token)
            raise

    def logout(self, token: str) -> None:
        """Commit the logout audit before returning successful session revocation."""
        with self.database.transaction() as connection:
            actor = self.actor(connection, token)
            write_audit(connection, actor, "auth.logout", str(actor.id), object_type="user")
        self.registry.revoke(token)

    def current(self, token: str) -> LoginSession:
        """Refresh the current principal after a grant change without accepting caller roles."""
        with self.database.transaction() as connection:
            return LoginSession(self.actor(connection, token), token)

    def bootstrap_admin(self, username: str, password: str) -> str:
        """Local CLI setup only: serialize the check using the existing revision row."""
        username = validate_username(username)
        password_hash = hash_password(password)
        with self.database.transaction() as connection:
            marker = connection.execute(
                select(SCHEMA_REVISIONS.c.revision)
                .where(SCHEMA_REVISIONS.c.revision == SCHEMA_VERSION)
                .with_for_update()
            ).first()
            if marker is None:
                raise ApplicationError("请先初始化数据库结构。")
            count = connection.execute(
                select(func.count())
                .select_from(USERS)
                .where(USERS.c.account_kind == AccountKind.ADMINISTRATOR)
            ).scalar_one()
            if count:
                raise AccessDenied("已存在管理员，后续管理员须由已有管理员创建。")
            return self._insert_admin(connection, None, username, password_hash)

    def create_admin(self, token: str, username: str, password: str) -> str:
        """Create a separate admin account rather than promoting an ordinary identity."""
        username = validate_username(username)
        password_hash = hash_password(password)
        with self.database.transaction() as connection:
            actor = self.require_admin(connection, token)
            return self._insert_admin(connection, actor, username, password_hash)

    @staticmethod
    def _insert_admin(connection, actor: User | None, username: str, password_hash: str) -> str:
        """Insert admin."""
        user_id = str(uuid4())
        connection.execute(
            USERS.insert().values(
                id=user_id,
                username=username,
                password_hash=password_hash,
                account_kind=AccountKind.ADMINISTRATOR,
            )
        )
        write_audit(
            connection,
            actor,
            "account.admin_created",
            user_id,
            object_type="user",
            details={"username": username},
        )
        return user_id

    def list_users(self, token: str) -> list[dict]:
        """Return an administrative account directory without any credential fields."""
        with self.database.transaction() as connection:
            self.require_admin(connection, token)
            rows = (
                connection.execute(
                    select(USERS.c.id, USERS.c.username, USERS.c.account_kind).order_by(
                        USERS.c.username
                    )
                )
                .mappings()
                .all()
            )
            return [dict(row) for row in rows]
