"""Encrypted device cache; acknowledgement follows server commit, so retries are safe."""

from contextlib import contextmanager
from datetime import datetime
import json
from pathlib import Path
import sqlite3
from uuid import uuid4

from ticketing.application.context import AccessDenied, ApplicationError
from ticketing.domain.common import utc_now
from ticketing.infrastructure.privacy import credential_digest


class OfflineDevice:
    """Per-account cached bundles and unsynced facts survive process restart locally."""

    def __init__(self, path: Path, privacy, clock=utc_now) -> None:
        """Init."""
        self.path, self.privacy, self.clock = path, privacy, clock
        self.sync_paused = False
        with self.connection() as connection:
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS bundles (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, encrypted BLOB NOT NULL,
                    active INTEGER NOT NULL DEFAULT 1);
                CREATE TABLE IF NOT EXISTS events (
                    id TEXT PRIMARY KEY, bundle_id TEXT NOT NULL, digest TEXT NOT NULL,
                    encrypted BLOB NOT NULL, acknowledged INTEGER NOT NULL DEFAULT 0,
                    UNIQUE(bundle_id, digest));
            """)

    @contextmanager
    def connection(self):
        """Use short-lived connections; the Tk worker may run on a different thread."""
        connection = sqlite3.connect(self.path)
        connection.row_factory = sqlite3.Row
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def store_bundle(self, user_id: str, encrypted: bytes) -> dict:
        """Store bundle."""
        bundle = json.loads(self.privacy.decrypt(encrypted))
        if bundle["checker_id"] != user_id:
            raise AccessDenied("离线资料不属于当前登录账号。")
        with self.connection() as connection:
            connection.execute(
                "INSERT OR REPLACE INTO bundles VALUES (?,?,?,1)",
                (bundle["id"], user_id, encrypted),
            )
        return {
            "id": bundle["id"],
            "session_id": bundle["session_id"],
            "session_label": bundle.get("session_label", "已下载场次"),
            "expires_at": bundle["expires_at"],
            "tickets": len(bundle["entries"]),
        }

    def bundles(self, user_id: str) -> list[dict]:
        """Bundles."""
        with self.connection() as connection:
            rows = connection.execute(
                "SELECT * FROM bundles WHERE owner=? AND active=1", (user_id,)
            )
            result = []
            for row in rows:
                bundle = json.loads(self.privacy.decrypt(row["encrypted"]))
                result.append(
                    {
                        "id": row["id"],
                        "session_id": bundle["session_id"],
                        "session_label": bundle.get("session_label", "已下载场次"),
                        "expires_at": bundle["expires_at"],
                        "tickets": len(bundle["entries"]),
                    }
                )
            return result

    def scan(self, user_id: str, bundle_id: str, raw_credential: str) -> dict:
        """No server/database call is made; stale authorization risks are explicit in the UI."""
        with self.connection() as connection:
            row = connection.execute(
                "SELECT * FROM bundles WHERE id=? AND owner=? AND active=1", (bundle_id, user_id)
            ).fetchone()
            if row is None:
                raise AccessDenied("请先联网下载当前账号的本场离线资料。")
            bundle = json.loads(self.privacy.decrypt(row["encrypted"]))
            now = self.clock()
            if not (
                datetime.fromisoformat(bundle["downloaded_at"])
                <= now
                < datetime.fromisoformat(bundle["expires_at"])
            ):
                raise ApplicationError("离线资料未生效或已到期，请联网刷新。")
            if (
                not datetime.fromisoformat(bundle["check_opens"])
                <= now
                < datetime.fromisoformat(bundle["check_closes"])
            ):
                raise ApplicationError("当前不在缓存资料标明的检票时段内。")
            digest = credential_digest(raw_credential.strip())
            item = next((entry for entry in bundle["entries"] if entry["digest"] == digest), None)
            if item is None:
                raise ApplicationError("离线缓存未找到该凭证；不要据此自动放行。")
            previous = connection.execute(
                "SELECT id FROM events WHERE bundle_id=? AND digest=?", (bundle_id, digest)
            ).fetchone()
            if previous:
                return {
                    "id": previous["id"],
                    "duplicate": True,
                    "name": item["name"],
                    "result": "本设备已记录该票，禁止重复放行。",
                }
            event = {"id": str(uuid4()), "digest": digest, "occurred_at": now.isoformat()}
            encrypted = self.privacy.encrypt(json.dumps(event, sort_keys=True))
            connection.execute(
                "INSERT INTO events VALUES (?,?,?,?,0)", (event["id"], bundle_id, digest, encrypted)
            )
            return {
                "id": event["id"],
                "name": item["name"],
                "type": item["type"],
                "seat": item["seat"],
                "duplicate": False,
                "result": "离线记录已缓存，恢复联网后须同步核对。",
            }

    def pending(self, user_id: str) -> list[dict]:
        """Pending."""
        with self.connection() as connection:
            result = []
            for bundle in connection.execute("SELECT * FROM bundles WHERE owner=?", (user_id,)):
                events = [
                    json.loads(self.privacy.decrypt(row["encrypted"]))
                    for row in connection.execute(
                        "SELECT * FROM events WHERE bundle_id=? AND acknowledged=0", (bundle["id"],)
                    )
                ]
                if events:
                    result.append(
                        {
                            "bundle_id": bundle["id"],
                            "encrypted_bundle": bundle["encrypted"],
                            "events": events,
                        }
                    )
            return result

    def acknowledge(self, user_id: str, bundle_id: str, outcomes: list[dict]) -> None:
        """Acknowledge."""
        with self.connection() as connection:
            owner = connection.execute(
                "SELECT owner FROM bundles WHERE id=?", (bundle_id,)
            ).fetchone()
            if owner is None or owner["owner"] != user_id:
                raise AccessDenied("不能确认其他账号的离线记录。")
            for outcome in outcomes:
                connection.execute(
                    "UPDATE events SET acknowledged=1 WHERE id=? AND bundle_id=?",
                    (outcome["id"], bundle_id),
                )

    def clear(self, user_id: str) -> None:
        """Logout disables all scanning caches; unsynced encrypted evidence is retained."""
        with self.connection() as connection:
            connection.execute("UPDATE bundles SET active=0 WHERE owner=?", (user_id,))
            ids = [
                row["id"]
                for row in connection.execute(
                    "SELECT id FROM bundles WHERE owner=? "
                    "AND NOT EXISTS (SELECT 1 FROM events WHERE bundle_id=bundles.id AND acknowledged=0)",
                    (user_id,),
                )
            ]
            for bundle_id in ids:
                connection.execute("DELETE FROM events WHERE bundle_id=?", (bundle_id,))
                connection.execute("DELETE FROM bundles WHERE id=?", (bundle_id,))
