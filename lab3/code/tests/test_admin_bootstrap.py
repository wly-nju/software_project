"""Isolated empty-database bootstrap without provisioning accounts in the user's database."""

import pytest
from sqlalchemy import create_engine

from ticketing.application.auth import AuthService
from ticketing.application.context import AccessDenied, Database
from ticketing.domain.access import Role
from ticketing.infrastructure.schema import SCHEMA_REVISIONS, SCHEMA_VERSION
from ticketing.infrastructure.tables import METADATA


def test_initial_admin_can_be_created_once_in_isolated_empty_store() -> None:
    """SQLite covers the empty-store branch only; MySQL locking/constraints use real tests."""
    engine = create_engine("sqlite://")
    try:
        METADATA.create_all(engine)
        with engine.begin() as connection:
            connection.execute(
                SCHEMA_REVISIONS.insert().values(revision=SCHEMA_VERSION, signature="unit-only")
            )
        auth = AuthService(Database(engine))
        password = "synthetic-bootstrap-password"
        auth.bootstrap_admin("unit_admin", password)
        session = auth.login("unit_admin", password)
        assert session.user.can_access(Role.ADMINISTRATOR)
        with pytest.raises(AccessDenied):
            auth.bootstrap_admin("second_admin", password)
    finally:
        engine.dispose()
