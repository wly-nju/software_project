"""Real transactional account, authorization and event workflows using rollback fixtures."""

from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
import json
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select

from ticketing.application import catalog as catalog_module
from ticketing.application.auth import AuthService
from ticketing.application.catalog import (
    CatalogService,
    EventDraft,
    EventRef,
    ScopedGrant,
    SessionDraft,
    TicketTypeDraft,
)
from ticketing.application.context import AccessDenied, ApplicationError, Database, LoginSession
from ticketing.domain.access import AccountKind, Role
from ticketing.domain.catalog import EventStatus
from ticketing.domain.common import StateConflict, utc_now
from ticketing.infrastructure.passwords import hash_password
from ticketing.infrastructure.tables import AUDIT_LOGS, ROLE_GRANTS, USERS

pytestmark = pytest.mark.mysql
TEST_PASSWORD = "synthetic-only-not-a-production-password"


@dataclass
class Environment:
    """Tokens are issued by real password login, not fabricated from fixture IDs."""

    auth: AuthService
    catalog: CatalogService
    admin: LoginSession
    user: LoginSession
    db: object
    seed: dict


@pytest.fixture(name="test_hash", scope="session")
def hash_fixture() -> str:
    """Reuse a synthetic fixture hash, without weakening production work factors."""
    return hash_password(TEST_PASSWORD)


@pytest.fixture(name="env")
def environment_fixture(mysql_db, mysql_seed, test_hash) -> Environment:
    """All service transactions become savepoints inside the existing rollback fixture."""
    for key in ("user", "admin"):
        mysql_db.execute(
            USERS.update().where(USERS.c.id == mysql_seed[key]).values(password_hash=test_hash)
        )
    auth = AuthService(Database(mysql_db))
    admin = auth.login("fixture_" + mysql_seed["admin"], TEST_PASSWORD)
    user = auth.login("fixture_" + mysql_seed["user"], TEST_PASSWORD)
    return Environment(auth, CatalogService(auth), admin, user, mysql_db, mysql_seed)


def ref(env: Environment, event_id: str) -> EventRef:
    """Get the actual latest aggregate version through authorized detail access."""
    detail = env.catalog.detail(env.admin.token, event_id)
    return EventRef(event_id, detail["version"])


def requested_event(env: Environment) -> str:
    """Normal registration never automatically grants organizer rights."""
    return env.catalog.request_creation(env.user.token, EventDraft("测试专用活动", "演出", "介绍"))


def configured_event(env: Environment) -> str:
    """Approve creation, then configure one session and one ticket type."""
    event_id = requested_event(env)
    env.catalog.decide_creation(env.admin.token, ref(env, event_id), True)
    now = utc_now()
    session_id = env.catalog.add_session(
        env.user.token,
        ref(env, event_id),
        SessionDraft(
            "测试城",
            "测试馆",
            now + timedelta(days=8),
            now + timedelta(days=8, hours=2),
            now + timedelta(days=1),
            now + timedelta(days=7),
            10,
        ),
    )
    env.catalog.add_ticket_type(
        env.user.token,
        ref(env, event_id),
        session_id,
        TicketTypeDraft("免费类别", 10, Decimal("0"), {"description": "测试规则"}),
    )
    return event_id


def approved_event(env: Environment, planned=None) -> str:
    """Creation approval and submitted-content approval are distinct decisions."""
    event_id = configured_event(env)
    env.catalog.submit_review(env.user.token, ref(env, event_id), planned or utc_now())
    env.catalog.review(env.admin.token, ref(env, event_id), True)
    return event_id


def test_registration_password_login_and_real_logout(env: Environment) -> None:
    """The persisted row is ordinary, the session is opaque and logout revokes it."""
    username = "registered_" + uuid4().hex
    user_id = env.auth.register(username, TEST_PASSWORD)
    row = env.db.execute(select(USERS).where(USERS.c.id == user_id)).one()
    assert row.account_kind == AccountKind.ORDINARY
    assert row.password_hash != TEST_PASSWORD and row.password_hash.startswith("scrypt$")
    session = env.auth.login(username, TEST_PASSWORD)
    assert session.token not in repr(session) and TEST_PASSWORD not in repr(session)
    with pytest.raises(AccessDenied):
        env.catalog.list_events(user_id)
    env.auth.logout(session.token)
    with pytest.raises(AccessDenied):
        env.catalog.list_events(session.token)


def test_duplicate_registration_and_generic_login_failure(env: Environment) -> None:
    """Unknown accounts and incorrect passwords neither leak login details nor issue tokens."""
    username = "fixture_" + env.seed["user"]
    with pytest.raises(ApplicationError):
        env.auth.register(username, TEST_PASSWORD)
    messages = []
    for name in (username, "missing_" + uuid4().hex):
        with pytest.raises(AccessDenied) as error:
            env.auth.login(name, "wrong")
        messages.append(str(error.value))
    assert messages[0] == messages[1]
    denied = env.db.execute(
        select(func.count())
        .select_from(AUDIT_LOGS)
        .where(AUDIT_LOGS.c.action == "auth.password_login", AUDIT_LOGS.c.result == "denied")
    ).scalar_one()
    assert denied == 2


def test_simulated_wechat_cannot_impersonate_admin(env: Environment) -> None:
    """The simulated provider always creates a separate ordinary demo identity."""
    session = env.auth.simulated_wechat_login()
    assert session.user.account_kind == AccountKind.ORDINARY
    assert session.user.username.startswith("wx_demo_")
    with pytest.raises(AccessDenied):
        env.auth.list_users(session.token)


def test_admin_provisioning_requires_existing_admin(env: Environment) -> None:
    """The bootstrap route cannot reset admins, and ordinary sessions cannot create one."""
    with pytest.raises(AccessDenied):
        env.auth.bootstrap_admin("another_" + uuid4().hex, TEST_PASSWORD)
    with pytest.raises(AccessDenied):
        env.auth.create_admin(env.user.token, "another_" + uuid4().hex, TEST_PASSWORD)
    username = "new_admin_" + uuid4().hex
    env.auth.create_admin(env.admin.token, username, TEST_PASSWORD)
    assert env.auth.login(username, TEST_PASSWORD).user.account_kind == AccountKind.ADMINISTRATOR


def test_creation_request_requires_admin_authorization(env: Environment) -> None:
    """The user's confirmed request/approval/grant flow cannot be bypassed."""
    event_id = requested_event(env)
    initial = ref(env, event_id)
    with pytest.raises(AccessDenied):
        env.catalog.edit_event(env.user.token, initial, EventDraft("越权", "演出"))
    with pytest.raises(AccessDenied):
        env.catalog.decide_creation(env.user.token, initial, True)
    env.catalog.decide_creation(env.admin.token, initial, True)
    with pytest.raises(StateConflict):
        env.catalog.edit_event(env.user.token, initial, EventDraft("旧版本", "演出"))
    env.catalog.edit_event(env.user.token, ref(env, event_id), EventDraft("已授权修改", "演出"))
    assert env.catalog.detail(env.user.token, event_id)["name"] == "已授权修改"


def test_full_rejection_resubmit_publication_withdrawal(env: Environment) -> None:
    """Complete the basic workflow while checking private/public visibility each time."""
    event_id = configured_event(env)
    assert not env.catalog.public_events(keyword="测试专用活动")
    env.catalog.submit_review(env.user.token, ref(env, event_id), utc_now())
    with pytest.raises(AccessDenied):
        env.catalog.review(env.user.token, ref(env, event_id), True)
    with pytest.raises(ApplicationError):
        env.catalog.review(env.admin.token, ref(env, event_id), False)
    env.catalog.review(env.admin.token, ref(env, event_id), False, "请完善介绍")
    assert env.catalog.detail(env.user.token, event_id)["feedback"] == "请完善介绍"
    env.catalog.edit_event(
        env.user.token, ref(env, event_id), EventDraft("测试专用活动", "演出", "新版")
    )
    env.catalog.submit_review(env.user.token, ref(env, event_id), utc_now())
    env.catalog.review(env.admin.token, ref(env, event_id), True)
    assert env.catalog.detail(env.user.token, event_id)["status"] == EventStatus.APPROVED
    env.catalog.publish(env.admin.token, ref(env, event_id))
    assert (
        len(env.catalog.public_events(keyword="测试专用活动", category="演出", city="测试城")) == 1
    )
    env.catalog.update_description(env.user.token, ref(env, event_id), "直接修改非核心简介")
    assert env.catalog.public_detail(event_id)["description"] == "直接修改非核心简介"
    with pytest.raises(StateConflict):
        env.catalog.edit_event(env.user.token, ref(env, event_id), EventDraft("绕过重审", "演出"))
    env.catalog.withdraw(env.admin.token, ref(env, event_id), "测试下架")
    assert not env.catalog.public_events(keyword="测试专用活动")
    with pytest.raises(ApplicationError):
        env.catalog.public_detail(event_id)


def test_revoked_grant_is_rechecked_on_same_login(env: Environment) -> None:
    """A stale desktop session must not preserve an organizer permission in memory."""
    event_id = configured_event(env)
    env.catalog.set_role(
        env.admin.token, ScopedGrant(str(env.user.user.id), Role.ORGANIZER, event_id), enabled=False
    )
    with pytest.raises(AccessDenied):
        env.catalog.edit_event(env.user.token, ref(env, event_id), EventDraft("越权", "演出"))


def test_audit_failure_rolls_back_creation_grant(env: Environment, monkeypatch) -> None:
    """Fail after business writes and prove both authorization and event version roll back."""
    event_id = requested_event(env)
    initial = ref(env, event_id)

    def fail_audit(*_args, **_kwargs):
        raise ApplicationError("合成审计故障")

    monkeypatch.setattr(catalog_module, "write_audit", fail_audit)
    with pytest.raises(ApplicationError, match="合成审计故障"):
        env.catalog.decide_creation(env.admin.token, initial, True)
    assert ref(env, event_id) == initial
    assert (
        env.db.execute(select(ROLE_GRANTS.c.id).where(ROLE_GRANTS.c.event_id == event_id)).first()
        is None
    )


def test_missing_configuration_and_cross_activity_session_are_rejected(env: Environment) -> None:
    """Incomplete review and a forged session ID do not partly update the aggregate."""
    event_id = requested_event(env)
    env.catalog.decide_creation(env.admin.token, ref(env, event_id), True)
    before = ref(env, event_id)
    with pytest.raises(ApplicationError):
        env.catalog.submit_review(env.user.token, before, utc_now())
    with pytest.raises(ApplicationError):
        env.catalog.add_ticket_type(
            env.user.token,
            before,
            env.seed["session"],
            TicketTypeDraft("越界票种", 1, Decimal("0"), {"description": "测试"}),
        )
    assert ref(env, event_id) == before


def test_live_schedule_and_missed_schedule_are_distinct(env: Environment) -> None:
    """No automatic catch-up rule is invented for a plan already missed offline."""
    planned = utc_now() + timedelta(minutes=10)
    event_id = approved_event(env, planned)
    with pytest.raises(StateConflict):
        env.catalog.publish(env.admin.token, ref(env, event_id))
    assert (
        env.catalog.publish_due(planned + timedelta(minutes=1), planned + timedelta(minutes=2)) == 0
    )
    assert env.catalog.detail(env.user.token, event_id)["status"] == EventStatus.APPROVED
    assert (
        env.catalog.publish_due(planned - timedelta(seconds=1), planned + timedelta(seconds=1)) == 1
    )
    assert (
        env.catalog.publish_due(planned - timedelta(seconds=1), planned + timedelta(seconds=1)) == 0
    )


def test_expired_before_approval_needs_explicit_publish(env: Environment) -> None:
    """Content approval does not implicitly decide how an overdue plan should be replayed."""
    now = utc_now()
    event_id = approved_event(env, now - timedelta(hours=1))
    assert env.catalog.publish_due(now - timedelta(hours=2), now + timedelta(seconds=1)) == 0
    env.catalog.publish(env.admin.token, ref(env, event_id))
    assert env.catalog.public_detail(event_id)["name"] == "测试专用活动"


def test_audit_queries_reject_ordinary_accounts_and_omit_passwords(env: Environment) -> None:
    """Neither a raw audit query nor an account directory leaks a password/hash."""
    with pytest.raises(AccessDenied):
        env.catalog.audit_logs(env.user.token)
    with pytest.raises(AccessDenied):
        env.auth.list_users(env.user.token)
    rows = env.catalog.audit_logs(env.admin.token)
    assert TEST_PASSWORD not in json.dumps(rows, default=str)
    assert "password_hash" not in json.dumps(env.auth.list_users(env.admin.token), default=str)


def test_regions_capacity_and_multiple_sessions(env: Environment) -> None:
    """Check aggregate region/type capacity, then submit a complete two-session activity."""
    event_id = requested_event(env)
    env.catalog.decide_creation(env.admin.token, ref(env, event_id), True)
    now = utc_now()
    sessions = []
    for day in (8, 9):
        sessions.append(
            env.catalog.add_session(
                env.user.token,
                ref(env, event_id),
                SessionDraft(
                    "测试城",
                    "测试馆",
                    now + timedelta(days=day),
                    now + timedelta(days=day, hours=2),
                    now + timedelta(days=1),
                    now + timedelta(days=7),
                    10,
                ),
            )
        )
    zone_id = env.catalog.add_zone(env.user.token, ref(env, event_id), sessions[0], "A区", 6)
    before = ref(env, event_id)
    with pytest.raises(ApplicationError):
        env.catalog.add_zone(env.user.token, before, sessions[0], "超限区域", 5)
    assert ref(env, event_id) == before
    env.catalog.add_ticket_type(
        env.user.token,
        ref(env, event_id),
        sessions[0],
        TicketTypeDraft("A区票", 4, Decimal("10"), {"description": "测试"}, zone_id),
    )
    with pytest.raises(ApplicationError):
        env.catalog.add_ticket_type(
            env.user.token,
            ref(env, event_id),
            sessions[0],
            TicketTypeDraft("区域超限", 3, Decimal("10"), {"description": "测试"}, zone_id),
        )
    with pytest.raises(ApplicationError):
        env.catalog.add_ticket_type(
            env.user.token,
            ref(env, event_id),
            sessions[0],
            TicketTypeDraft("场次超限", 7, Decimal("10"), {"description": "测试"}),
        )
    env.catalog.add_seat(env.user.token, ref(env, event_id), sessions[0], zone_id, "A01")
    env.catalog.add_ticket_type(
        env.user.token,
        ref(env, event_id),
        sessions[1],
        TicketTypeDraft("免费类别", 10, Decimal("0"), {"description": "测试"}),
    )
    env.catalog.submit_review(env.user.token, ref(env, event_id), now + timedelta(days=1))
    assert len(env.catalog.detail(env.user.token, event_id)["sessions"]) == 2


def test_checker_and_organizer_scopes_can_coexist(env: Environment) -> None:
    """The same ordinary account may hold different, narrowly scoped roles."""
    event_id = configured_event(env)
    env.catalog.set_role(
        env.admin.token,
        ScopedGrant(str(env.user.user.id), Role.CHECKER, env.seed["session"]),
        enabled=True,
    )
    actor = env.auth.actor(env.db, env.user.token)
    assert actor.can_access(Role.CHECKER, session_id=UUID(env.seed["session"]))
    assert not actor.can_access(Role.CHECKER, session_id=UUID(env.seed["other_session"]))
    assert actor.can_access(Role.ORGANIZER, event_id=UUID(event_id))
    with pytest.raises(AccessDenied):
        env.catalog.edit_event(
            env.user.token, ref(env, env.seed["event"]), EventDraft("无活动授权", "演出")
        )


def test_other_account_cannot_read_private_request(env: Environment) -> None:
    """Owning a different login does not authorize guessing an activity's UUID."""
    event_id = requested_event(env)
    username = "outsider_" + uuid4().hex
    env.auth.register(username, TEST_PASSWORD)
    outsider = env.auth.login(username, TEST_PASSWORD)
    with pytest.raises(AccessDenied):
        env.catalog.detail(outsider.token, event_id)
