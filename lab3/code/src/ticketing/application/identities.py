"""Simulated spectator registration, encrypted storage and masked self-service listing."""

from dataclasses import dataclass
import re
import unicodedata

from sqlalchemy import select

from ticketing.application.auth import AuthService
from ticketing.application.context import AccessDenied, ApplicationError, write_audit
from ticketing.domain.access import Role
from ticketing.domain.common import utc_now
from ticketing.infrastructure.privacy import Privacy
from ticketing.infrastructure.tables import IDENTITIES, USER_SPECTATORS, USER_PROFILES


@dataclass(frozen=True)
class SpectatorInput:
    """Only a transient input; sensitive fields are never shown by repr."""

    name: str
    document: str
    phone: str

    def __repr__(self) -> str:
        """Repr."""
        return "SpectatorInput(<private>)"


def normalize_document(document: str) -> str:
    """Demo IDs make synthetic testing explicit; real IDs receive format checks only."""
    normalized = "".join(unicodedata.normalize("NFKC", document).split()).upper()
    if not re.fullmatch(r"(?:[0-9]{15}|[0-9]{17}[0-9X]|DEMO-[A-Z0-9_-]{4,64})", normalized):
        raise ApplicationError("证件应为15/18位格式，或DEMO-开头的演示证件。此处不是真实实名认证。")
    return normalized


class IdentityService:
    """Shared identities cannot be overwritten by another purchasing account."""

    def __init__(self, auth: AuthService, privacy: Privacy) -> None:
        """Init."""
        self.auth, self.privacy = auth, privacy
        self.database = auth.database

    def add(self, token: str, draft: SpectatorInput) -> str:
        """Allow proxy purchases through explicit account/identity links."""
        document = normalize_document(draft.document)
        name, phone = draft.name.strip(), unicodedata.normalize("NFKC", draft.phone).strip()
        if not name or len(name) > 128 or not re.fullmatch(r"\+?[0-9]{7,20}", phone):
            raise ApplicationError("姓名应为1～128个字符，手机号应为7～20位数字（可带+）。")
        key = self.privacy.identity_key(document)
        with self.database.transaction() as connection:
            actor = self.auth.actor(connection, token, lock=True)
            if not actor.can_access(Role.PARTICIPANT):
                raise AccessDenied("请使用普通账号维护观演人资料。")
            existing = connection.execute(
                select(IDENTITIES).where(IDENTITIES.c.identity_key == key).with_for_update()
            ).first()
            if existing:
                if (
                    existing.display_name != name
                    or self.privacy.decrypt(existing.encrypted_phone) != phone
                ):
                    raise ApplicationError("该证件已登记，姓名或手机号不一致，不能覆盖已有资料。")
            else:
                connection.execute(
                    IDENTITIES.insert().values(
                        identity_key=key,
                        display_name=name,
                        encrypted_id=self.privacy.encrypt(document),
                        encrypted_phone=self.privacy.encrypt(phone),
                    )
                )
            linked = connection.execute(
                select(USER_SPECTATORS).where(
                    USER_SPECTATORS.c.user_id == str(actor.id),
                    USER_SPECTATORS.c.identity_key == key,
                )
            ).first()
            if not linked:
                connection.execute(
                    USER_SPECTATORS.insert().values(user_id=str(actor.id), identity_key=key)
                )
                write_audit(
                    connection,
                    actor,
                    "spectator.added",
                    str(actor.id),
                    object_type="user",
                    details={"identity_key": key},
                )
        return key

    def list(self, token: str) -> list[dict]:
        """Do not return decrypted document or phone even for a linked spectator."""
        with self.database.transaction() as connection:
            actor = self.auth.actor(connection, token)
            rows = connection.execute(
                select(IDENTITIES)
                .join(USER_SPECTATORS, USER_SPECTATORS.c.identity_key == IDENTITIES.c.identity_key)
                .where(USER_SPECTATORS.c.user_id == str(actor.id))
            ).all()
            result = []
            for row in rows:
                document, phone = (
                    self.privacy.decrypt(row.encrypted_id),
                    self.privacy.decrypt(row.encrypted_phone),
                )
                result.append(
                    {
                        "id": row.identity_key,
                        "name": row.display_name,
                        "document_masked": document[:3] + "********" + document[-4:],
                        "phone_masked": phone[:3] + "****" + phone[-4:],
                    }
                )
            return result

    def verify_self(self, token: str, identity_key: str, nickname: str = "") -> None:
        """Explicit simulated platform verification; never confuse a proxy link with self-ID."""
        with self.database.transaction() as connection:
            actor = self.auth.actor(connection, token)
            if not actor.can_access(Role.PARTICIPANT):
                raise AccessDenied("请使用普通账号进行模拟实名认证。")
            linked = connection.execute(
                select(USER_SPECTATORS).where(
                    USER_SPECTATORS.c.user_id == str(actor.id),
                    USER_SPECTATORS.c.identity_key == identity_key,
                )
            ).first()
            if not linked:
                raise AccessDenied("请先登记本人演示观演资料。")
            existing = connection.execute(
                select(USER_PROFILES)
                .where(USER_PROFILES.c.user_id == str(actor.id))
                .with_for_update()
            ).first()
            if existing and existing.identity_key != identity_key:
                raise ApplicationError("该账号已确认本人模拟身份，不能改绑为他人。")
            if len(nickname.strip()) > 128:
                raise ApplicationError("昵称不能超过128个字符。")
            if existing:
                connection.execute(
                    USER_PROFILES.update()
                    .where(USER_PROFILES.c.user_id == str(actor.id))
                    .values(nickname=nickname.strip())
                )
            else:
                connection.execute(
                    USER_PROFILES.insert().values(
                        user_id=str(actor.id),
                        identity_key=identity_key,
                        nickname=nickname.strip(),
                        verified_at=utc_now(),
                    )
                )
            write_audit(
                connection,
                actor,
                "profile.simulated_verification",
                str(actor.id),
                object_type="user",
                details={"simulation": True},
            )

    def profile(self, token: str) -> dict:
        """Profile metadata carries no decrypted personal information."""
        with self.database.transaction() as connection:
            actor = self.auth.actor(connection, token)
            row = (
                connection.execute(
                    select(USER_PROFILES).where(USER_PROFILES.c.user_id == str(actor.id))
                )
                .mappings()
                .first()
            )
            return (
                dict(row)
                if row
                else {
                    "user_id": str(actor.id),
                    "identity_key": None,
                    "nickname": "",
                    "verified_at": None,
                }
            )
