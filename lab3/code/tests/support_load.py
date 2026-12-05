"""Opt-in committed synthetic dataset with guarded cleanup of its own UUID graph only."""

from datetime import timedelta
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
from uuid import uuid4

from sqlalchemy import select

from ticketing.domain.access import AccountKind, Role
from ticketing.domain.catalog import EventStatus, SalesStatus
from ticketing.domain.common import utc_now
from ticketing.domain.orders import OrderState, TicketState
from ticketing.infrastructure.passwords import hash_password
from ticketing.infrastructure.privacy import credential_digest
from ticketing.infrastructure.tables import (
    ACTIVE_CLAIMS,
    AUDIT_LOGS,
    CREDENTIALS,
    EVENTS,
    IDENTITIES,
    METADATA,
    NOTIFICATIONS,
    ORDERS,
    PAYMENTS,
    REFUNDS,
    ROLE_GRANTS,
    SESSIONS,
    TICKETS,
    TICKET_TYPES,
    USERS,
    USER_SPECTATORS,
)
from ticketing.infrastructure.tables.workflows import OFFLINE_BUNDLES, REFUND_BATCHES, TRANSFERS


def fingerprints(engine):
    """Do not serialize actual original records, credentials or identity ciphertext into evidence."""
    with engine.connect() as connection:
        return {
            table.name: sorted(
                sha256(json.dumps(list(row), default=str, ensure_ascii=True).encode()).hexdigest()
                for row in connection.execute(select(table))
            )
            for table in METADATA.sorted_tables
        }


def insert_batches(connection, table, rows):
    """Keep each packet small enough for the local MySQL default packet size."""
    for start in range(0, len(rows), 400):
        connection.execute(table.insert(), rows[start : start + 400])


class LoadDataset:
    """The caller must run cleanup in finally, including after partially failed setup."""

    def __init__(
        self,
        engine,
        privacy,
        *,
        event_count=100,
        user_count=1000,
        ticket_count=10000,
        purchase_count=1600,
    ):
        self.engine, self.privacy = engine, privacy
        self.marker = "load_" + uuid4().hex[:12]
        self.user_ids = [str(uuid4()) for _ in range(user_count)]
        self.event_ids = [str(uuid4()) for _ in range(event_count)]
        self.session_ids = [str(uuid4()) for _ in range(event_count * 2)]
        self.type_ids = [[str(uuid4()) for _ in range(3)] for _ in self.session_ids]
        self.ticket_ids = [str(uuid4()) for _ in range(ticket_count)]
        self.order_ids = [str(uuid4()) for _ in self.ticket_ids]
        self.purchase_keys = []
        self.purchase_count = purchase_count
        self.base_count = ticket_count
        self.identity_keys = []
        self.credentials = []
        self.now = utc_now()
        self.starts = self.now + timedelta(minutes=20)
        self.original = fingerprints(engine)

    def seed(self):
        """One committed graph meets the specified scale; all names and documents are synthetic."""
        password_hash = hash_password("synthetic-load-fixture-not-a-real-account")
        identities, links = [], []
        for index in range(self.base_count + self.purchase_count):
            document = "DEMO-LOAD-" + uuid4().hex.upper()
            key = self.privacy.identity_key(document)
            self.identity_keys.append(key)
            if index >= self.base_count:
                self.purchase_keys.append(key)
            user_index = (index if index < self.base_count else index - self.base_count) % len(
                self.user_ids
            )
            identities.append(
                {
                    "identity_key": key,
                    "display_name": "合成压测观演人",
                    "encrypted_id": self.privacy.encrypt(document),
                    "encrypted_phone": self.privacy.encrypt("13800000000"),
                }
            )
            links.append({"user_id": self.user_ids[user_index], "identity_key": key})
        orders, tickets, claims, credentials = [], [], [], []
        for index, ticket_id in enumerate(self.ticket_ids):
            sid = self.session_ids[index % len(self.session_ids)]
            type_id = self.type_ids[index % len(self.session_ids)][0]
            buyer = self.user_ids[index % len(self.user_ids)]
            orders.append(
                {
                    "id": self.order_ids[index],
                    "request_id": str(uuid4()),
                    "payload_digest": "0" * 64,
                    "buyer_user_id": buyer,
                    "session_id": sid,
                    "state": OrderState.CONFIRMED,
                    "total_amount": Decimal("0"),
                    "created_at": self.now,
                }
            )
            tickets.append(
                {
                    "id": ticket_id,
                    "order_id": self.order_ids[index],
                    "session_id": sid,
                    "ticket_type_id": type_id,
                    "identity_key": self.identity_keys[index],
                    "holder_user_id": buyer,
                    "paid_price": Decimal("0"),
                    "state": TicketState.REGISTERED,
                    "created_at": self.now,
                    "rule_snapshot": {
                        "starts_at": self.starts.isoformat(),
                        "event_name": "合成压测活动",
                        "ticket_type_name": "合成免费类别",
                        "price": "0",
                        "rules": {},
                    },
                }
            )
            claims.append(
                {
                    "ticket_id": ticket_id,
                    "session_id": sid,
                    "identity_key": self.identity_keys[index],
                }
            )
            credential_id = str(uuid4())
            raw = self.privacy.credential(ticket_id, credential_id)
            self.credentials.append(raw)
            credentials.append(
                {
                    "id": credential_id,
                    "ticket_id": ticket_id,
                    "token_digest": credential_digest(raw),
                }
            )
        self.save_manifest()
        with self.engine.begin() as connection:
            insert_batches(
                connection,
                USERS,
                [
                    {
                        "id": identifier,
                        "username": self.marker + "_" + str(index),
                        "password_hash": password_hash,
                        "account_kind": AccountKind.ORDINARY,
                    }
                    for index, identifier in enumerate(self.user_ids)
                ],
            )
            insert_batches(connection, IDENTITIES, identities)
            insert_batches(connection, USER_SPECTATORS, links)
            insert_batches(
                connection,
                EVENTS,
                [
                    {
                        "id": identifier,
                        "owner_user_id": self.user_ids[0],
                        "name": "自动性能验证（合成数据）" + str(index),
                        "category": self.marker,
                        "status": EventStatus.PUBLISHED,
                        "publish_at": self.now,
                    }
                    for index, identifier in enumerate(self.event_ids)
                ],
            )
            insert_batches(
                connection,
                SESSIONS,
                [
                    {
                        "id": identifier,
                        "event_id": self.event_ids[index // 2],
                        "city": "合成测试城市",
                        "venue": "合成测试场馆",
                        "starts_at": self.starts,
                        "ends_at": self.starts + timedelta(hours=2),
                        "sales_opens_at": self.now - timedelta(hours=1),
                        "sales_closes_at": self.now + timedelta(minutes=15),
                        "capacity": 30000,
                        "sales_status": SalesStatus.OPEN,
                    }
                    for index, identifier in enumerate(self.session_ids)
                ],
            )
            insert_batches(
                connection,
                TICKET_TYPES,
                [
                    {
                        "id": identifier,
                        "session_id": self.session_ids[index],
                        "name": "合成票种" + str(position),
                        "capacity": 10000,
                        "price": price,
                        "rules": {"description": "合成测试标准规则"},
                    }
                    for index, identifiers in enumerate(self.type_ids)
                    for position, (identifier, price) in enumerate(
                        zip(identifiers, (Decimal("0"), Decimal("10"), Decimal("30")))
                    )
                ],
            )
            insert_batches(
                connection,
                ROLE_GRANTS,
                [
                    {"user_id": self.user_ids[0], "role": Role.CHECKER, "session_id": identifier}
                    for identifier in self.session_ids
                ],
            )
            insert_batches(connection, ORDERS, orders)
            insert_batches(connection, TICKETS, tickets)
            insert_batches(connection, ACTIVE_CLAIMS, claims)
            insert_batches(connection, CREDENTIALS, credentials)
        return {
            "users": len(self.user_ids),
            "activities": len(self.event_ids),
            "sessions": len(self.session_ids),
            "types_per_session": 3,
            "registration_records": self.base_count,
        }

    @staticmethod
    def batches(values):
        """Bound SQL placeholder counts for both reads and deletes."""
        values = list(values)
        return [values[index : index + 300] for index in range(0, len(values), 300)]

    def linked_ids(self, connection, output, criterion, values):
        """Fetch IDs using indexed small IN predicates instead of a huge NOT IN plan."""
        return [
            value
            for batch in self.batches(values)
            for value in connection.execute(select(output).where(criterion.in_(batch))).scalars()
        ]

    def cleanup_targets(self, connection):
        """Resolve exact fixture-owned IDs and reject all outside purchasing/identity references."""
        users = set(self.user_ids)
        for batch in self.batches(self.session_ids):
            owners = connection.execute(
                select(ORDERS.c.buyer_user_id).where(ORDERS.c.session_id.in_(batch))
            ).scalars()
            if any(owner not in users for owner in owners):
                raise RuntimeError("Fixture has outside orders; automatic cleanup refused.")
        for batch in self.batches(self.identity_keys):
            linked = connection.execute(
                select(USER_SPECTATORS.c.user_id).where(USER_SPECTATORS.c.identity_key.in_(batch))
            ).scalars()
            if any(owner not in users for owner in linked):
                raise RuntimeError("Fixture has outside identity links; automatic cleanup refused.")
        ids = {
            "users": self.user_ids,
            "events": self.event_ids,
            "sessions": self.session_ids,
            "ticket_types": [value for group in self.type_ids for value in group],
            "identities": self.identity_keys,
        }
        for name, table, column, values in [
            ("orders", ORDERS, ORDERS.c.buyer_user_id, self.user_ids),
            ("tickets", TICKETS, TICKETS.c.session_id, self.session_ids),
            ("notifications", NOTIFICATIONS, NOTIFICATIONS.c.recipient_user_id, self.user_ids),
            ("refund_batches", REFUND_BATCHES, REFUND_BATCHES.c.session_id, self.session_ids),
            ("offline_bundles", OFFLINE_BUNDLES, OFFLINE_BUNDLES.c.session_id, self.session_ids),
        ]:
            ids[name] = self.linked_ids(connection, table.c.id, column, values)
        ids["payments"] = self.linked_ids(
            connection, PAYMENTS.c.id, PAYMENTS.c.order_id, ids["orders"]
        )
        ids["refunds"] = self.linked_ids(
            connection, REFUNDS.c.id, REFUNDS.c.payment_id, ids["payments"]
        )
        ids["transfers"] = self.linked_ids(
            connection, TRANSFERS.c.id, TRANSFERS.c.ticket_id, ids["tickets"]
        )
        device_events = []
        for table in METADATA.sorted_tables:
            if table.name in ids or "id" not in table.c or table is AUDIT_LOGS:
                continue
            owned = []
            for foreign in table.foreign_keys:
                if foreign.column.table.name in ids:
                    owned.extend(
                        self.linked_ids(
                            connection, table.c.id, foreign.parent, ids[foreign.column.table.name]
                        )
                    )
            if owned:
                ids[table.name] = list(set(owned))
                if table.name == "offline_events":
                    device_events.extend(
                        self.linked_ids(connection, table.c.device_event_id, table.c.id, owned)
                    )
        objects = [value for values in ids.values() for value in values]
        objects.extend(device_events)
        targets = {}
        for table in METADATA.sorted_tables:
            if table.name in ids:
                column = table.c.identity_key if table is IDENTITIES else table.c.id
                targets[table.name] = [(column, ids[table.name])]
            else:
                targets[table.name] = [
                    (foreign.parent, ids[foreign.column.table.name])
                    for foreign in table.foreign_keys
                    if foreign.column.table.name in ids
                ]
            if table is AUDIT_LOGS:
                targets[table.name].append((table.c.object_id, objects))
                # Recovery is audited as system work. An already-cleaned device event may
                # have no remaining FK row, so preserve ownership through its logged scope.
                sessions = set(self.session_ids)
                automatic = [
                    row.id
                    for row in connection.execute(
                        select(AUDIT_LOGS.c.id, AUDIT_LOGS.c.before_after).where(
                            AUDIT_LOGS.c.actor_user_id.is_(None)
                        )
                    )
                    if row.before_after.get("subject_user_id") in users
                    and row.before_after.get("session_id") in sessions
                ]
                targets[table.name].append((table.c.id, automatic))
        return targets

    def save_manifest(self):
        """An ignored UUID/hash-only manifest allows cleanup even after the load process exits."""
        path = Path(__file__).resolve().parents[1] / "artifacts" / (self.marker + "-manifest.json")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    name: getattr(self, name)
                    for name in (
                        "marker",
                        "user_ids",
                        "event_ids",
                        "session_ids",
                        "type_ids",
                        "identity_keys",
                        "original",
                    )
                }
            ),
            encoding="utf-8",
        )

    def cleanup(self):
        """Delete only fixture-owned IDs in bounded batches, keeping every original record."""
        with self.engine.begin() as connection:
            targets = self.cleanup_targets(connection)
            for table in reversed(METADATA.sorted_tables):
                for column, values in targets[table.name]:
                    for batch in self.batches(values):
                        connection.execute(table.delete().where(column.in_(batch)))
        if fingerprints(self.engine) != self.original:
            raise RuntimeError(
                "Original database fingerprint changed; inspect evidence before continuing."
            )
        return True
