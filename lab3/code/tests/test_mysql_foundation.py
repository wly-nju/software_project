"""Real MySQL foreign keys, CHECKs, uniqueness and transaction rollback behavior."""

from decimal import Decimal
from uuid import uuid4

import pytest
from pymysql.constants import ER
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError

from ticketing.domain.access import Role
from ticketing.domain.common import utc_now
from ticketing.domain.orders import PaymentState, TicketState
from ticketing.infrastructure.schema import initialize_schema, inspect_schema
from ticketing.infrastructure.tables import (
    ACTIVE_CLAIMS,
    CREDENTIALS,
    ORDERS,
    PAYMENTS,
    ROLE_GRANTS,
    SESSIONS,
    TICKETS,
    TICKET_TYPES,
)

pytestmark = pytest.mark.mysql
FOREIGN_KEY_ERRORS = (ER.NO_REFERENCED_ROW, ER.NO_REFERENCED_ROW_2)


def insert_ticket(connection, data, **overrides) -> str:
    """Create a historical ticket; active uniqueness is enforced by active_claims."""
    values = {
        "id": str(uuid4()),
        "order_id": data["order"],
        "session_id": data["session"],
        "ticket_type_id": data["type"],
        "identity_key": data["identities"][0],
        "holder_user_id": data["user"],
        "paid_price": Decimal("10.00"),
        "rule_snapshot": {"policy": "original"},
        "state": TicketState.REGISTERED,
    }
    values.update(overrides)
    connection.execute(TICKETS.insert().values(**values))
    return values["id"]


def assert_rejected(connection, statement, code: int | tuple[int, ...]) -> None:
    """Check exact error families; drivers may classify CHECK as OperationalError."""
    with pytest.raises(DBAPIError) as error:
        with connection.begin_nested():
            connection.execute(statement)
    expected = (code,) if isinstance(code, int) else code
    assert error.value.orig.args[0] in expected


def test_schema_initialization_is_repeatable(mysql_engine) -> None:
    """A matching installation must not recreate tables or reset the revision."""
    before = inspect_schema(mysql_engine)
    assert initialize_schema(mysql_engine) == before


def test_ticket_type_cannot_cross_sessions(mysql_db, mysql_seed) -> None:
    """A plain foreign key to type.id alone would miss this conflict."""
    with pytest.raises(DBAPIError) as error:
        with mysql_db.begin_nested():
            insert_ticket(mysql_db, mysql_seed, ticket_type_id=mysql_seed["other_type"])
    assert error.value.orig.args[0] in FOREIGN_KEY_ERRORS


def test_order_cannot_contain_another_session_ticket(mysql_db, mysql_seed) -> None:
    """The master order and child ticket share a composite session foreign key."""
    with pytest.raises(DBAPIError) as error:
        with mysql_db.begin_nested():
            insert_ticket(mysql_db, mysql_seed, order_id=mysql_seed["other_order"])
    assert error.value.orig.args[0] in FOREIGN_KEY_ERRORS


def test_duplicate_active_identity_is_rejected(mysql_db, mysql_seed) -> None:
    """Historical tickets may repeat an identity, current claims may not."""
    first = insert_ticket(mysql_db, mysql_seed)
    second = insert_ticket(mysql_db, mysql_seed)
    mysql_db.execute(
        ACTIVE_CLAIMS.insert().values(
            ticket_id=first,
            session_id=mysql_seed["session"],
            identity_key=mysql_seed["identities"][0],
        )
    )
    assert_rejected(
        mysql_db,
        ACTIVE_CLAIMS.insert().values(
            ticket_id=second,
            session_id=mysql_seed["session"],
            identity_key=mysql_seed["identities"][0],
        ),
        1062,
    )


def test_duplicate_active_seat_is_rejected(mysql_db, mysql_seed) -> None:
    """Different identities still compete for the same seat."""
    for index in (0, 1):
        identity = mysql_seed["identities"][index]
        ticket_id = insert_ticket(
            mysql_db, mysql_seed, identity_key=identity, seat_id=mysql_seed["seat"]
        )
        statement = ACTIVE_CLAIMS.insert().values(
            ticket_id=ticket_id,
            session_id=mysql_seed["session"],
            identity_key=identity,
            seat_id=mysql_seed["seat"],
        )
        if index == 0:
            mysql_db.execute(statement)
        else:
            assert_rejected(mysql_db, statement, 1062)


def test_multiple_unseated_claims_are_allowed(mysql_db, mysql_seed) -> None:
    """NULL seats must not prevent different people using non-seated ticket types."""
    for identity in mysql_seed["identities"]:
        ticket_id = insert_ticket(mysql_db, mysql_seed, identity_key=identity)
        mysql_db.execute(
            ACTIVE_CLAIMS.insert().values(
                ticket_id=ticket_id,
                session_id=mysql_seed["session"],
                identity_key=identity,
                seat_id=None,
            )
        )


def test_payment_history_links_order_and_deduplicates_provider(mysql_db, mysql_seed) -> None:
    """Several attempts may belong to one order, but a provider result is unique."""
    transaction_id = str(uuid4())
    values = {
        "order_id": mysql_seed["order"],
        "original_account": "simulated-fixture",
        "amount": Decimal("10"),
        "state": PaymentState.FAILED,
    }
    mysql_db.execute(PAYMENTS.insert().values(**values, provider_transaction_id=transaction_id))
    mysql_db.execute(PAYMENTS.insert().values(**values, provider_transaction_id=str(uuid4())))
    assert_rejected(
        mysql_db, PAYMENTS.insert().values(**values, provider_transaction_id=transaction_id), 1062
    )
    values["order_id"] = str(uuid4())
    assert_rejected(
        mysql_db,
        PAYMENTS.insert().values(**values, provider_transaction_id=str(uuid4())),
        FOREIGN_KEY_ERRORS,
    )


def test_credentials_retain_history_with_only_one_current(mysql_db, mysql_seed) -> None:
    """Replacing a credential leaves its revoked predecessor in the database."""
    ticket_id = insert_ticket(mysql_db, mysql_seed)
    first_id = str(uuid4())
    mysql_db.execute(
        CREDENTIALS.insert().values(id=first_id, ticket_id=ticket_id, token_digest="1" * 64)
    )
    second = CREDENTIALS.insert().values(ticket_id=ticket_id, token_digest="2" * 64)
    assert_rejected(mysql_db, second, 1062)
    mysql_db.execute(
        CREDENTIALS.update().where(CREDENTIALS.c.id == first_id).values(revoked_at=utc_now())
    )
    mysql_db.execute(second)
    rows = (
        mysql_db.execute(
            select(CREDENTIALS.c.active_ticket_id).where(CREDENTIALS.c.ticket_id == ticket_id)
        )
        .scalars()
        .all()
    )
    assert len(rows) == 2 and rows.count(ticket_id) == 1 and rows.count(None) == 1


def test_admin_cannot_receive_an_ordinary_role(mysql_db, mysql_seed) -> None:
    """Composite account-kind foreign key blocks bypassing the domain validator."""
    assert_rejected(
        mysql_db,
        ROLE_GRANTS.insert().values(
            user_id=mysql_seed["admin"],
            account_kind="ordinary",
            role=Role.ORGANIZER,
            event_id=mysql_seed["event"],
        ),
        FOREIGN_KEY_ERRORS,
    )


def test_negative_capacity_is_rejected_by_mysql(mysql_db, mysql_seed) -> None:
    """This exercises a MySQL CHECK, rather than relying on Python validation."""
    assert_rejected(
        mysql_db,
        SESSIONS.update().where(SESSIONS.c.id == mysql_seed["session"]).values(capacity=-1),
        3819,
    )


def test_price_change_preserves_ticket_snapshot_and_utc_time(mysql_db, mysql_seed) -> None:
    """Updating current configuration must not rewrite past ticket values."""
    ticket_id = insert_ticket(mysql_db, mysql_seed)
    mysql_db.execute(
        TICKET_TYPES.update()
        .where(TICKET_TYPES.c.id == mysql_seed["type"])
        .values(price=Decimal("20"), rules={"policy": "new"})
    )
    row = mysql_db.execute(select(TICKETS).where(TICKETS.c.id == ticket_id)).one()
    assert row.paid_price == Decimal("10.00") and row.rule_snapshot == {"policy": "original"}
    assert row.created_at.utcoffset().total_seconds() == 0


def test_duplicate_request_id_is_rejected(mysql_db, mysql_seed) -> None:
    """A different insert cannot turn a retried request into a second order."""
    original = mysql_db.execute(select(ORDERS).where(ORDERS.c.id == mysql_seed["order"])).one()
    assert_rejected(
        mysql_db,
        ORDERS.insert().values(
            request_id=original.request_id,
            payload_digest=original.payload_digest,
            buyer_user_id=original.buyer_user_id,
            session_id=original.session_id,
            state=original.state,
            total_amount=original.total_amount,
        ),
        1062,
    )
