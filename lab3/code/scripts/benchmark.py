"""Explicit full REQ-033 HTTP load verification; use only the dedicated local lab database."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import platform
import statistics
import sys
from threading import Thread
import time
from uuid import uuid4

from sqlalchemy import select

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))

from support_load import LoadDataset  # pylint: disable=wrong-import-position
from ticketing.api import LocalServer  # pylint: disable=wrong-import-position
from ticketing.application.runtime import Services  # pylint: disable=wrong-import-position
from ticketing.infrastructure.tables import (
    ACTIVE_CLAIMS,
    TICKETS,
)  # pylint: disable=wrong-import-position


def source_digest():
    """Bind measurements to the application and verifier sources actually on disk."""
    digest = sha256()
    for directory in (ROOT / "src", ROOT / "scripts", ROOT / "tests"):
        for path in sorted(directory.rglob("*.py")):
            digest.update(path.relative_to(ROOT).as_posix().encode())
            digest.update(path.read_bytes())
    return digest.hexdigest()


def run_requests(server, cases, qps):
    """Open-loop schedule; actual send times and every failed response are retained."""
    start = time.perf_counter()

    def send(case):
        method, path, body, token = case
        client = HTTPConnection("127.0.0.1", server.server_port, timeout=8)
        sent = time.perf_counter()
        code, kind, outcome = 0, "network_failure", False
        try:
            encoded = json.dumps(body).encode() if body is not None else None
            client.request(
                method,
                path,
                encoded,
                {"Content-Type": "application/json", "Authorization": "Bearer " + token},
            )
            response = client.getresponse()
            code = response.status
            payload = json.loads(response.read())
            kind = "success" if payload.get("ok") else payload.get("kind", "unknown")
            outcome = (
                code == 200
                and payload.get("ok") is True
                or code == 409
                and kind == "business_rejected"
            )
        except (OSError, ValueError):
            pass
        finally:
            client.close()
        elapsed = (time.perf_counter() - sent) * 1000
        return {
            "sent_seconds": round(sent - start, 6),
            "elapsed_ms": round(elapsed, 3),
            "http_status": code,
            "kind": kind,
            "success": bool(outcome and elapsed <= 3000),
        }

    with ThreadPoolExecutor(max_workers=96) as pool:
        futures = []
        for index, case in enumerate(cases):
            delay = start + index / qps - time.perf_counter()
            if delay > 0:
                time.sleep(delay)
            futures.append(pool.submit(send, case))
        results = [future.result() for future in futures]
    latencies = sorted(row["elapsed_ms"] for row in results)
    buckets = {}
    for row in results:
        bucket = int(row["sent_seconds"])
        buckets[str(bucket)] = buckets.get(str(bucket), 0) + 1
    return {
        "count": len(results),
        "target_qps": qps,
        "actual_sent_per_second": buckets,
        "average_ms": statistics.mean(latencies),
        "p99_ms": latencies[math.ceil(0.99 * len(latencies)) - 1],
        "successes": sum(row["success"] for row in results),
        "genuine_success_paths": sum(row["http_status"] == 200 for row in results),
        "samples": results,
    }


def main():
    """A caller must opt in to temporary committed data; cleanup is always attempted."""
    parser = argparse.ArgumentParser(description="真实HTTP性能检查；临时提交合成数据后按UUID清理")
    parser.add_argument("--confirm-dedicated-db", action="store_true", required=True)
    parser.add_argument(
        "--output", type=Path, default=ROOT.parent / "evidence" / "complete-performance.json"
    )
    args = parser.parse_args()
    services = Services.load(ROOT / "config.local.toml")
    dataset = LoadDataset(services.engine, services.store.privacy)
    server, thread = None, None
    report = {
        "date": "2026-11-30",
        "source_digest_before": source_digest(),
        "environment": {
            "os": platform.platform(),
            "python": platform.python_version(),
            "logical_cpus": os.cpu_count(),
        },
        "groups": {},
        "passed": False,
    }

    def save():
        args.output.write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

    try:
        report["dataset"] = dataset.seed()
        print(
            "SYNTHETIC_DATA_READY: 100 activities, 200 sessions, 600 types, 10000 registrations, 1000 users",
            flush=True,
        )
        tokens = [services.auth.registry.issue(identifier) for identifier in dataset.user_ids]
        server = LocalServer(services, 0)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        # No maintenance worker is started: only fixture HTTP requests run in this verification server.
        purchase_index, scan_index = 0, 0

        def cases_for(name, count):
            nonlocal purchase_index, scan_index
            cases = []
            for index in range(count):
                if name == "list":
                    cases.append(("GET", "/api/events?category=" + dataset.marker, None, ""))
                elif name == "detail":
                    cases.append(
                        (
                            "GET",
                            "/api/events/" + dataset.event_ids[index % len(dataset.event_ids)],
                            None,
                            "",
                        )
                    )
                elif name == "order":
                    position = purchase_index
                    sid_index = position % len(dataset.session_ids)
                    cases.append(
                        (
                            "POST",
                            "/api/orders",
                            {
                                "request_id": str(uuid4()),
                                "session_id": dataset.session_ids[sid_index],
                                "items": [
                                    {
                                        "identity_key": dataset.purchase_keys[position],
                                        "ticket_type_id": dataset.type_ids[sid_index][1],
                                        "expected_price": "10",
                                    }
                                ],
                            },
                            tokens[position % len(tokens)],
                        )
                    )
                    purchase_index += 1
                else:
                    position = scan_index
                    cases.append(
                        (
                            "POST",
                            "/api/checkins",
                            {
                                "session_id": dataset.session_ids[
                                    position % len(dataset.session_ids)
                                ],
                                "credential": dataset.credentials[position],
                            },
                            tokens[0],
                        )
                    )
                    scan_index += 1
            return cases

        specifications = {
            "list": (50, 1000, 500, 1000),
            "detail": (50, 1000, 800, 1500),
            "order": (20, 500, 1500, 3000),
            "checkin": (30, 800, 500, 1000),
        }
        for name, (qps, count, average_limit, p99_limit) in specifications.items():
            group = {"warmup": run_requests(server, cases_for(name, 100), qps), "rounds": []}
            report["groups"][name] = group
            for round_index in range(3):
                result = run_requests(server, cases_for(name, count), qps)
                group["rounds"].append(result)
                save()
                print(
                    json.dumps(
                        {
                            "group": name,
                            "round": round_index + 1,
                            "average_ms": result["average_ms"],
                            "p99_ms": result["p99_ms"],
                            "successes": result["successes"],
                            "count": count,
                        },
                        ensure_ascii=False,
                    ),
                    flush=True,
                )
            group["three_round_mean_average_ms"] = statistics.mean(
                row["average_ms"] for row in group["rounds"]
            )
            group["three_round_mean_p99_ms"] = statistics.mean(
                row["p99_ms"] for row in group["rounds"]
            )
            group["passed"] = (
                group["three_round_mean_average_ms"] <= average_limit
                and group["three_round_mean_p99_ms"] <= p99_limit
                and all(
                    row["successes"] == row["count"] and row["genuine_success_paths"] > 0
                    for row in group["rounds"]
                )
            )
        with services.engine.connect() as connection:
            ticket_rows = connection.execute(
                select(TICKETS).where(TICKETS.c.session_id.in_(dataset.session_ids))
            ).all()
            claims = connection.execute(
                select(ACTIVE_CLAIMS).where(ACTIVE_CLAIMS.c.session_id.in_(dataset.session_ids))
            ).all()
            assert len(claims) == dataset.base_count + dataset.purchase_count == len(ticket_rows)
            assert len({(row.session_id, row.identity_key) for row in claims}) == len(claims)
            assert all(
                row.state in {"pending_payment", "registered", "checked_in"} for row in ticket_rows
            )
        report["database_consistent"] = True
        report["passed"] = all(group["passed"] for group in report["groups"].values())
    finally:
        if server:
            server.shutdown()
            server.server_close()
        if thread:
            thread.join(timeout=5)
        try:
            report["original_records_preserved"] = dataset.cleanup()
        finally:
            services.engine.dispose()
            report["source_digest_after"] = source_digest()
            report["sources_unchanged"] = (
                report["source_digest_before"] == report["source_digest_after"]
            )
            report["passed"] = report["passed"] and report["sources_unchanged"]
            save()
    print(
        json.dumps(
            {
                "performance_passed": report["passed"],
                "original_records_preserved": report["original_records_preserved"],
            }
        ),
        flush=True,
    )
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
