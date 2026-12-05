"""Restart-safe bounded periodic jobs compose the persistent workflow services."""

from ticketing.application.context import ApplicationError
from ticketing.domain.common import DomainError


class Maintenance:  # pylint: disable=too-few-public-methods
    """One failed job does not prevent other independent recovery jobs from running."""

    def __init__(self, services) -> None:
        """Init."""
        self.services = services

    def tick(self) -> dict:
        """Tick."""
        services = self.services
        jobs = {
            "payment_results": services.payments.recover,
            "refund_results": services.refunds.recover,
            "expired_orders": services.payments.expire_due,
            "expired_transfers": services.transfers.expire_due,
            "waitlists": services.waitlist.maintain,
            "absence": services.checkins.mark_due,
            "notifications": services.notifications.maintain,
            "offline_uploads": services.recover_offline,
        }
        result = {}
        for name, job in jobs.items():
            try:
                result[name] = job()
            except (ApplicationError, DomainError):
                result[name] = "retry"
        return result
