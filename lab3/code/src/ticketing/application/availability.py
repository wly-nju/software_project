"""Batched advisory availability uses the same session, type, zone and seat capacity limits."""

from collections import Counter, defaultdict

from sqlalchemy import func, select

from ticketing.infrastructure.tables import (
    ACTIVE_CLAIMS,
    SESSION_SEATS,
    SESSION_ZONES,
    TICKETS,
    TICKET_TYPES,
)


class InventoryView:
    """Queries aggregate claims in MySQL instead of returning every attendee for public lists."""

    def __init__(self):
        """Initialize one immutable-in-use read model per query transaction."""
        self.types = defaultdict(list)
        self.by_type, self.by_session, self.by_zone = Counter(), Counter(), Counter()
        self.zones, self.empty_seats = {}, Counter()

    @classmethod
    def load(cls, connection, session_ids):
        """Read a consistent aggregate in four queries, regardless of activity count."""
        result = cls()
        for item in connection.execute(
            select(TICKET_TYPES).where(TICKET_TYPES.c.session_id.in_(session_ids))
        ).mappings():
            result.types[item["session_id"]].append(dict(item))
        grouped = connection.execute(
            select(
                ACTIVE_CLAIMS.c.session_id,
                TICKETS.c.ticket_type_id,
                TICKET_TYPES.c.zone_id,
                func.count().label("occupied"),
            )
            .join(TICKETS, TICKETS.c.id == ACTIVE_CLAIMS.c.ticket_id)
            .join(TICKET_TYPES, TICKET_TYPES.c.id == TICKETS.c.ticket_type_id)
            .where(ACTIVE_CLAIMS.c.session_id.in_(session_ids))
            .group_by(ACTIVE_CLAIMS.c.session_id, TICKETS.c.ticket_type_id, TICKET_TYPES.c.zone_id)
        ).all()
        for group in grouped:
            result.by_type[group.ticket_type_id] = group.occupied
            result.by_session[group.session_id] += group.occupied
            if group.zone_id:
                result.by_zone[group.zone_id] += group.occupied
        result.zones = {
            row.id: row.capacity
            for row in connection.execute(
                select(SESSION_ZONES).where(SESSION_ZONES.c.session_id.in_(session_ids))
            )
        }
        result.empty_seats = Counter(
            dict(
                connection.execute(
                    select(SESSION_SEATS.c.zone_id, func.count())
                    .outerjoin(
                        ACTIVE_CLAIMS,
                        (ACTIVE_CLAIMS.c.session_id == SESSION_SEATS.c.session_id)
                        & (ACTIVE_CLAIMS.c.seat_id == SESSION_SEATS.c.id),
                    )
                    .where(
                        SESSION_SEATS.c.session_id.in_(session_ids),
                        ACTIVE_CLAIMS.c.ticket_id.is_(None),
                    )
                    .group_by(SESSION_SEATS.c.zone_id)
                ).all()
            )
        )
        return result

    def type_room(self, session, item):
        """A displayed type never offers more than its shared limits; checkout rechecks under lock."""
        if not item["enabled"]:
            return 0
        remaining = min(
            session["capacity"] - self.by_session[session["id"]],
            item["capacity"] - self.by_type[item["id"]],
        )
        if item["zone_id"]:
            remaining = min(remaining, self.zones[item["zone_id"]] - self.by_zone[item["zone_id"]])
        if item["rules"].get("seat_required"):
            remaining = min(remaining, self.empty_seats[item["zone_id"]])
        return max(0, remaining)

    def session_room(self, session):
        """Multiple seated types sharing one zone cannot multiply its physical empty seats."""
        unzoned, groups = 0, defaultdict(lambda: [0, 0])
        for item in self.types[session["id"]]:
            if not item["enabled"]:
                continue
            room = max(0, item["capacity"] - self.by_type[item["id"]])
            if not item["zone_id"]:
                unzoned += room
            else:
                groups[item["zone_id"]][bool(item["rules"].get("seat_required"))] += room
        total = unzoned
        for zone_id, (standing, seated) in groups.items():
            total += max(
                0,
                min(
                    self.zones[zone_id] - self.by_zone[zone_id],
                    standing + min(seated, self.empty_seats[zone_id]),
                ),
            )
        return max(0, min(session["capacity"] - self.by_session[session["id"]], total))
