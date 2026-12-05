"""Controlled process exits for REQ-036; inputs must belong to a synthetic load fixture."""

import argparse
import base64
from decimal import Decimal
import json
import os
from pathlib import Path

from sqlalchemy import select

from ticketing.application import booking as booking_module
from ticketing.application.booking import BookingItem, BookingRequest
from ticketing.application.payments import PaymentRequest
from ticketing.application.runtime import Services
from ticketing.domain.orders import PaymentState
from ticketing.infrastructure.tables import EVENTS, SESSIONS, USERS


def main():
    """Only this worker exits; no database server, user application or parent process is killed."""
    parser = argparse.ArgumentParser()
    parser.add_argument("scenario", choices=("order_abort", "payment_abort", "offline_abort"))
    parser.add_argument("--input", type=Path, required=True)
    args = parser.parse_args()
    data = json.loads(args.input.read_text(encoding="utf-8"))
    root = Path(__file__).resolve().parents[1]
    services = Services.load(root / "config.local.toml")
    with services.store.database.transaction() as connection:
        user = connection.execute(select(USERS).where(USERS.c.id == data["user_id"])).one()
        category = connection.execute(
            select(EVENTS.c.category)
            .join(SESSIONS, SESSIONS.c.event_id == EVENTS.c.id)
            .where(SESSIONS.c.id == data["session_id"])
        ).scalar_one()
        assert (
            data["marker"].startswith("load_")
            and user.username.startswith(data["marker"] + "_")
            and category == data["marker"]
        )
    token = services.auth.registry.issue(data["user_id"])
    if args.scenario == "order_abort":

        def terminate_transaction(*_args, **_kwargs):
            """The order/claims are written but the business transaction has not committed."""
            os._exit(73)

        booking_module.write_audit = terminate_transaction
        services.booking.create_order(
            token,
            BookingRequest(
                data["request_id"],
                data["session_id"],
                (BookingItem(data["identity_key"], data["type_id"], Decimal("10")),),
            ),
        )
    elif args.scenario == "payment_abort":
        services.payments.simulate(
            token,
            PaymentRequest(
                data["payment_request_id"],
                data["order_id"],
                PaymentState.SUCCEEDED,
                defer_result=True,
            ),
        )
        os._exit(74)
    else:
        original = services.checkins.record_locked
        calls = 0

        def interrupt_second(*args, **kwargs):
            """One event has committed; the second upload transaction is interrupted."""
            nonlocal calls
            calls += 1
            if calls == 2:
                os._exit(75)
            return original(*args, **kwargs)

        services.checkins.record_locked = interrupt_second
        services.checkins.sync(token, base64.b64decode(data["bundle"]), data["events"])
    raise AssertionError("Controlled exit hook was not reached")


if __name__ == "__main__":
    main()
