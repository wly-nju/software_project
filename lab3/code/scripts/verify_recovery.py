"""Actual child-process crashes, restarted runtime and once-only persistent recovery checks."""

# The test-only dataset module is resolved after adding the adjacent tests directory.
# pylint: disable=wrong-import-position

import base64
from decimal import Decimal
import json
from pathlib import Path
import subprocess
import sys
import time
from uuid import uuid4

from sqlalchemy import func, select

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))

from support_load import LoadDataset
from ticketing.application.booking import BookingItem, BookingRequest
from ticketing.application.runtime import Services
from ticketing.infrastructure.offline import OfflineDevice
from ticketing.infrastructure.tables import ACTIVE_CLAIMS, CREDENTIALS, ORDERS, PAYMENTS, TICKETS
from ticketing.infrastructure.tables.workflows import CHECKINS, OFFLINE_EVENTS


def main():
    """The verifier only owns synthetic UUIDs; always preserve outside rows on cleanup."""
    services = Services.load(ROOT / "config.local.toml")
    dataset = LoadDataset(
        services.engine,
        services.store.privacy,
        event_count=2,
        user_count=4,
        ticket_count=8,
        purchase_count=4,
    )
    output = ROOT.parent / "evidence" / "complete-recovery.json"
    report = {
        "date": "2026-11-30",
        "method": "actual os._exit in separate backend child processes",
        "scenarios": [],
    }
    work = ROOT / "artifacts" / ("recovery-" + uuid4().hex)
    work.mkdir(parents=True)

    def save():
        output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def crash(name, data, exit_code):
        path = work / (name + ".json")
        path.write_text(json.dumps(data), encoding="utf-8")
        result = subprocess.run(
            [sys.executable, str(ROOT / "scripts/recovery_worker.py"), name, "--input", str(path)],
            cwd=ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=25,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        assert result.returncode == exit_code, (result.returncode, result.stdout, result.stderr)
        started = time.monotonic()
        services.engine.dispose()
        restarted = Services.load(ROOT / "config.local.toml")
        return started, restarted

    try:
        dataset.seed()
        body = {
            "marker": dataset.marker,
            "user_id": dataset.user_ids[0],
            "session_id": dataset.session_ids[0],
            "type_id": dataset.type_ids[0][1],
            "request_id": str(uuid4()),
            "identity_key": dataset.purchase_keys[0],
        }
        started, restarted = crash("order_abort", body, 73)
        token = restarted.auth.registry.issue(dataset.user_ids[0])
        request = BookingRequest(
            body["request_id"],
            body["session_id"],
            (BookingItem(body["identity_key"], body["type_id"], Decimal("10")),),
        )
        order_id = restarted.booking.create_order(token, request)
        assert restarted.booking.create_order(token, request) == order_id
        with restarted.engine.connect() as connection:
            assert (
                connection.execute(
                    select(func.count())
                    .select_from(ORDERS)
                    .where(ORDERS.c.request_id == body["request_id"])
                ).scalar_one()
                == 1
            )
            assert (
                connection.execute(
                    select(func.count()).select_from(TICKETS).where(TICKETS.c.order_id == order_id)
                ).scalar_one()
                == 1
            )
        elapsed = time.monotonic() - started
        assert elapsed <= 30
        report["scenarios"].append(
            {
                "name": "order_transaction_crash",
                "worker_exit": 73,
                "recovered_seconds": elapsed,
                "once_only_order_and_claim": True,
            }
        )
        services = restarted
        save()
        print(json.dumps(report["scenarios"][-1]), flush=True)

        body.update(order_id=order_id, payment_request_id=str(uuid4()))
        started, restarted = crash("payment_abort", body, 74)
        assert "retry" not in restarted.maintain().values()
        token = restarted.auth.registry.issue(dataset.user_ids[0])
        with restarted.engine.connect() as connection:
            payment_id = connection.execute(
                select(PAYMENTS.c.id).where(PAYMENTS.c.order_id == order_id)
            ).scalar_one()
        restarted.payments.deliver(token, payment_id)
        restarted.payments.deliver(token, payment_id)
        with restarted.engine.connect() as connection:
            child = connection.execute(select(TICKETS).where(TICKETS.c.order_id == order_id)).one()
            assert child.state == "registered"
            assert (
                connection.execute(
                    select(func.count())
                    .select_from(CREDENTIALS)
                    .where(CREDENTIALS.c.ticket_id == child.id, CREDENTIALS.c.revoked_at.is_(None))
                ).scalar_one()
                == 1
            )
            assert (
                connection.execute(
                    select(func.count())
                    .select_from(ACTIVE_CLAIMS)
                    .where(ACTIVE_CLAIMS.c.ticket_id == child.id)
                ).scalar_one()
                == 1
            )
        elapsed = time.monotonic() - started
        assert elapsed <= 30
        report["scenarios"].append(
            {
                "name": "durable_payment_result_crash_and_duplicates",
                "worker_exit": 74,
                "recovered_seconds": elapsed,
                "one_effective_credential_and_claim": True,
            }
        )
        services = restarted
        save()
        print(json.dumps(report["scenarios"][-1]), flush=True)

        encrypted = services.checkins.download(token, dataset.session_ids[0])
        device = OfflineDevice(work / "device.local.sqlite", services.store.privacy)
        cached = device.store_bundle(dataset.user_ids[0], encrypted)
        for index in (0, len(dataset.session_ids)):
            device.scan(dataset.user_ids[0], cached["id"], dataset.credentials[index])
        events = device.pending(dataset.user_ids[0])[0]["events"]
        body.update(bundle=base64.b64encode(encrypted).decode(), events=events)
        started, restarted = crash("offline_abort", body, 75)
        token = restarted.auth.registry.issue(dataset.user_ids[0])
        recovered_device = OfflineDevice(work / "device.local.sqlite", restarted.store.privacy)
        group = recovered_device.pending(dataset.user_ids[0])[0]
        outcomes = restarted.checkins.sync(token, group["encrypted_bundle"], group["events"])
        assert all(row["state"] == "accepted" for row in outcomes)
        recovered_device.acknowledge(dataset.user_ids[0], group["bundle_id"], outcomes)
        assert not recovered_device.pending(dataset.user_ids[0])
        ids = [dataset.ticket_ids[index] for index in (0, len(dataset.session_ids))]
        with restarted.engine.connect() as connection:
            assert (
                connection.execute(
                    select(func.count())
                    .select_from(CHECKINS)
                    .where(CHECKINS.c.ticket_id.in_(ids), CHECKINS.c.effective.is_(True))
                ).scalar_one()
                == 2
            )
            assert (
                connection.execute(
                    select(func.count())
                    .select_from(OFFLINE_EVENTS)
                    .where(OFFLINE_EVENTS.c.ticket_id.in_(ids))
                ).scalar_one()
                == 2
            )
        elapsed = time.monotonic() - started
        assert elapsed <= 30
        report["scenarios"].append(
            {
                "name": "offline_upload_process_crash",
                "worker_exit": 75,
                "recovered_seconds": elapsed,
                "one_effective_checkin_per_ticket": True,
                "encrypted_local_queue_recovered": True,
            }
        )
        services = restarted
        report["passed"] = True
        print(json.dumps(report["scenarios"][-1]), flush=True)
    finally:
        report["original_records_preserved"] = dataset.cleanup()
        services.engine.dispose()
        save()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
