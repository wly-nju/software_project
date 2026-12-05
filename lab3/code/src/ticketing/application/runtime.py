"""One composition root shared by the desktop and loopback verification API."""

from dataclasses import dataclass
from pathlib import Path
from sqlalchemy import Engine

from ticketing.application.auth import AuthService
from ticketing.application.booking import BookingService
from ticketing.application.catalog import CatalogService
from ticketing.application.cancellations import CancellationService
from ticketing.application.changes import ChangeService
from ticketing.application.checkins import CheckinService
from ticketing.application.context import ApplicationError, Database, system_job
from ticketing.application.identities import IdentityService
from ticketing.application.maintenance import Maintenance
from ticketing.application.notifications import NotificationService
from ticketing.application.payments import PaymentService
from ticketing.application.refunds import RefundService
from ticketing.application.reports import ReportService
from ticketing.application.search import SearchService
from ticketing.application.ticket_store import TicketStore
from ticketing.application.transfers import TransferService
from ticketing.application.waitlist import WaitlistService
from ticketing.infrastructure.config import load_database_settings
from ticketing.infrastructure.database import create_database_engine
from ticketing.infrastructure.offline import OfflineDevice
from ticketing.infrastructure.privacy import Privacy, initialize_keys
from ticketing.infrastructure.schema import inspect_schema


@dataclass
class Services:  # pylint: disable=too-many-instance-attributes
    """Explicit composition fields are services, not independent mutable business state."""

    auth: AuthService
    catalog: CatalogService
    engine: Engine
    identities: IdentityService
    booking: BookingService
    payments: PaymentService
    store: TicketStore
    waitlist: WaitlistService
    refunds: RefundService
    cancellations: CancellationService
    transfers: TransferService
    checkins: CheckinService
    notifications: NotificationService
    search: SearchService
    reports: ReportService
    changes: ChangeService
    device: OfflineDevice

    @classmethod
    def load(cls, path: Path) -> "Services":
        """Connection, schema, original keys and local cache are checked off the UI thread."""
        engine = create_database_engine(load_database_settings(path))
        try:
            if not inspect_schema(engine).initialized:
                raise ApplicationError("请先执行schema-init（新库）或schema-upgrade（旧库）。")
            database = Database(engine)
            privacy = Privacy(initialize_keys(database, path.parent / "security.local.toml"))
            auth = AuthService(database)
            store = TicketStore(auth, privacy)
            catalog = CatalogService(auth)
            return cls(
                auth,
                catalog,
                engine,
                IdentityService(auth, privacy),
                BookingService(store),
                PaymentService(store),
                store,
                WaitlistService(store),
                RefundService(store),
                CancellationService(store),
                TransferService(store),
                CheckinService(store),
                NotificationService(store),
                SearchService(store, catalog),
                ReportService(store),
                ChangeService(store, catalog),
                OfflineDevice(path.parent / "offline.local.sqlite", privacy),
            )
        except Exception:
            engine.dispose()
            raise

    def maintain(self) -> dict:
        """Every job reads persistent current state and may be safely repeated."""
        return Maintenance(self).tick()

    @system_job
    def sync_offline(self, token: str) -> list[dict]:
        """Use the current authenticated account; cached owner IDs are never caller authority."""
        with self.store.database.transaction() as connection:
            actor = self.auth.actor(connection, token)
            user_id = str(actor.id)
        results = []
        for group in self.device.pending(user_id):
            outcomes = self.checkins.sync(token, group["encrypted_bundle"], group["events"])
            self.device.acknowledge(user_id, group["bundle_id"], outcomes)
            results.extend(outcomes)
        return results

    def recover_offline(self) -> int:
        """Reconnect resumes each logged-in owner's encrypted queue; logout/restart never bypass login."""
        if self.device.sync_paused:
            return 0
        return sum(len(self.sync_offline(session.token)) for session in self.auth.registry.active())
