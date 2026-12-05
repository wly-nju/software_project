"""Scoped roles from REQ-002/003; authentication is implemented separately."""

from dataclasses import dataclass
from enum import StrEnum
from uuid import UUID

from ticketing.domain.common import DomainError


class AccountKind(StrEnum):
    """Administrator accounts never also act as ordinary accounts."""

    ORDINARY = "ordinary"
    ADMINISTRATOR = "administrator"


class Role(StrEnum):
    """Roles describe authority, not four separate user tables."""

    PARTICIPANT = "participant"
    ORGANIZER = "organizer"
    CHECKER = "checker"
    ADMINISTRATOR = "administrator"


@dataclass(frozen=True)
class RoleGrant:
    """Only organizer and checker roles require an explicit scoped grant."""

    user_id: UUID
    role: Role
    event_id: UUID | None = None
    session_id: UUID | None = None

    def __post_init__(self) -> None:
        """Post init."""
        valid_event = self.role == Role.ORGANIZER and self.event_id and not self.session_id
        valid_session = self.role == Role.CHECKER and self.session_id and not self.event_id
        if not (valid_event or valid_session):
            raise DomainError("组织者必须关联活动，检票人员必须关联场次，不得混用授权范围。")


@dataclass(frozen=True)
class User:
    """An account and its current grants, without plaintext login credentials."""

    id: UUID
    username: str
    account_kind: AccountKind = AccountKind.ORDINARY
    grants: tuple[RoleGrant, ...] = ()

    def __post_init__(self) -> None:
        """Post init."""
        if not self.username.strip():
            raise DomainError("账号不能为空。")
        if any(grant.user_id != self.id for grant in self.grants):
            raise DomainError("授权不属于当前账号。")
        if self.account_kind == AccountKind.ADMINISTRATOR and self.grants:
            raise DomainError("管理员账号不能兼任普通角色。")

    def can_access(
        self, role: Role, *, event_id: UUID | None = None, session_id: UUID | None = None
    ) -> bool:
        """Check the requested role and scope without an implicit global grant."""
        if self.account_kind == AccountKind.ADMINISTRATOR:
            return role == Role.ADMINISTRATOR
        if role == Role.PARTICIPANT:
            return True
        return any(
            grant.role == role
            and (
                role == Role.ORGANIZER
                and event_id is not None
                and grant.event_id == event_id
                or role == Role.CHECKER
                and session_id is not None
                and grant.session_id == session_id
            )
            for grant in self.grants
        )
