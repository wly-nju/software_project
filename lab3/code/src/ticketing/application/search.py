"""Combined public search uses batched reads, then aggregates multi-session display state."""

from collections import defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from threading import Lock

from sqlalchemy import func, select

from ticketing.application.context import ApplicationError
from ticketing.application.availability import InventoryView
from ticketing.domain.catalog import EventStatus, SalesStatus
from ticketing.infrastructure.tables import (
    AUDIT_LOGS,
    EVENTS,
    ORDERS,
    SESSIONS,
    TICKETS,
)


class SearchService:
    """Only published activity records are public; cancelled sessions remain visibly labelled."""

    def __init__(self, store, catalog) -> None:
        """Init."""
        self.store, self.catalog, self.database = store, catalog, store.database
        self._cache_lock = Lock()
        self._snapshot = None
        self._snapshot_stamp = None
        self._snapshot_deadline = None

    def public_snapshot(self, connection):
        """Cache only public read data; committed audit changes invalidate it across processes.

        Every application mutation and its audit commit together. The first read in this
        transaction observes their common snapshot. A one-second upper bound plus exact
        next business-time boundary also invalidates the view without a write.
        """
        stamp = tuple(
            connection.execute(
                select(func.count(), func.max(AUDIT_LOGS.c.created_at)).select_from(AUDIT_LOGS)
            ).one()
        )
        with self._cache_lock:
            now = self.store.now()
            if (
                self._snapshot is not None
                and stamp == self._snapshot_stamp
                and now < self._snapshot_deadline
            ):
                return self._snapshot
            event_rows = [
                dict(row)
                for row in connection.execute(
                    select(EVENTS).where(EVENTS.c.status == EventStatus.PUBLISHED)
                ).mappings()
            ]
            ids = [row["id"] for row in event_rows]
            sessions = defaultdict(list)
            for row in connection.execute(
                select(SESSIONS).where(SESSIONS.c.event_id.in_(ids))
            ).mappings():
                sessions[row["event_id"]].append(dict(row))
            session_ids = [row["id"] for group in sessions.values() for row in group]
            inventory = InventoryView.load(connection, session_ids)
            hot = dict(
                connection.execute(
                    select(ORDERS.c.session_id, func.count(TICKETS.c.id))
                    .join(TICKETS, TICKETS.c.order_id == ORDERS.c.id)
                    .where(ORDERS.c.session_id.in_(session_ids))
                    .group_by(ORDERS.c.session_id)
                ).all()
            )
            boundaries = [
                value
                for group in sessions.values()
                for row in group
                for value in (
                    row["sales_opens_at"],
                    row["sales_closes_at"],
                    row["starts_at"],
                    row["ends_at"],
                )
                if value > now
            ]
            self._snapshot_deadline = min([now + timedelta(seconds=1), *boundaries])
            self._snapshot = event_rows, sessions, inventory, hot
            self._snapshot_stamp = stamp
            return self._snapshot

    def query(self, filters: dict | None = None) -> list[dict]:
        """Query."""
        filters = filters or {}
        self.validate_filters(filters)
        with self.database.transaction() as connection:
            event_rows, sessions, inventory, hot = self.public_snapshot(connection)
        types = inventory.types
        result = []
        for event in event_rows:
            if (
                filters.get("keyword")
                and filters["keyword"].casefold()
                not in (event["name"] + " " + event["description"]).casefold()
            ):
                continue
            if filters.get("category") and event["category"] != filters["category"]:
                continue
            group = sessions[event["id"]]
            if not group:
                continue
            matching = [row for row in group if self._matches(row, types[row["id"]], filters)]
            if not matching:
                continue
            active = [row for row in group if row["sales_status"] != SalesStatus.CANCELLED]
            labels = [self._label(row) for row in active]
            priority = {"预约中": 0, "售票中": 1, "即将开演": 2, "暂停": 3, "已结束": 4}
            label = min(labels, key=priority.get) if labels else "已取消"
            prices = [item["price"] for row in group for item in types[row["id"]]]
            available = sum(
                inventory.session_room(row) for row in active if self._label(row) == "售票中"
            )
            full = bool(active) and all(inventory.session_room(row) == 0 for row in active)
            statuses = {label}
            if full:
                statuses.add("满额")
            if available > 0:
                statuses.add("有余量")
            if filters.get("status") and filters["status"] not in statuses:
                continue
            result.append(
                {
                    **event,
                    "city": " / ".join(sorted({row["city"] for row in group})),
                    "venue": " / ".join(sorted({row["venue"] for row in group})),
                    "display_status": label,
                    "sold_out": full,
                    "available": available,
                    "min_price": min(prices) if prices else Decimal(0),
                    "max_price": max(prices) if prices else Decimal(0),
                    "sales_opens_at": min(row["sales_opens_at"] for row in group),
                    "starts_at": min(row["starts_at"] for row in group),
                    "heat": sum(hot.get(row["id"], 0) for row in group),
                }
            )
        order = filters.get("sort", "开售时间")
        key = {
            "开售时间": "sales_opens_at",
            "热度": "heat",
            "价格": "min_price",
            "演出时间": "starts_at",
        }.get(order)
        if key is None:
            raise ApplicationError("未知排序方式。")
        result.sort(key=lambda row: row[key], reverse=order in {"开售时间", "热度"})
        result.sort(key=lambda row: row["display_status"] == "已取消")
        return result

    @staticmethod
    def validate_filters(filters):
        """Bad ranges receive feedback even when no public activity currently exists."""
        try:
            start = (
                datetime.fromisoformat(filters["date_from"]).date()
                if filters.get("date_from")
                else None
            )
            end = (
                datetime.fromisoformat(filters["date_to"]).date()
                if filters.get("date_to")
                else None
            )
            lower = Decimal(str(filters.get("min_price") or "0"))
            upper = Decimal(str(filters.get("max_price") or "999999999999"))
            if (
                (start and end and start > end)
                or not lower.is_finite()
                or not upper.is_finite()
                or not 0 <= lower <= upper
            ):
                raise ValueError
            if filters.get("charge", "全部") not in {"全部", "免费", "收费"}:
                raise ValueError
        except (ValueError, TypeError, ArithmeticError) as exc:
            raise ApplicationError("日期、价格范围或免费/收费筛选格式不正确。") from exc

    def _label(self, session) -> str:
        """Label."""
        now = self.store.now()
        if session["sales_status"] == SalesStatus.PAUSED:
            return "暂停"
        if now >= session["ends_at"] or session["sales_status"] == SalesStatus.ENDED:
            return "已结束"
        if now < session["sales_opens_at"]:
            return "预约中"
        if now < session["sales_closes_at"]:
            return "售票中"
        return "即将开演"

    @staticmethod
    def _matches(session, types, filters) -> bool:
        """Matches."""
        for key in ("city", "venue"):
            if filters.get(key) and filters[key].casefold() not in session[key].casefold():
                return False
        try:
            if (
                filters.get("date_from")
                and session["starts_at"].astimezone(timezone(timedelta(hours=8))).date()
                < datetime.fromisoformat(filters["date_from"]).date()
            ):
                return False
            if (
                filters.get("date_to")
                and session["starts_at"].astimezone(timezone(timedelta(hours=8))).date()
                > datetime.fromisoformat(filters["date_to"]).date()
            ):
                return False
            lower = Decimal(str(filters.get("min_price") or "0"))
            upper = Decimal(str(filters.get("max_price") or "999999999999"))
            if not lower.is_finite() or not upper.is_finite() or lower < 0 or lower > upper:
                raise ValueError
        except (ValueError, ArithmeticError) as exc:
            raise ApplicationError("日期或价格范围格式不正确。") from exc
        mode = filters.get("charge", "全部")
        return any(
            lower <= row["price"] <= upper
            and (
                mode == "全部"
                or mode == "免费"
                and row["price"] == 0
                or mode == "收费"
                and row["price"] > 0
            )
            for row in types
        )

    def detail(self, event_id: str) -> dict:
        """Detail."""
        return self.catalog.public_detail(event_id)
