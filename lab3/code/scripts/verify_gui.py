"""Hidden Tk end-to-end walkthrough with real services, synthetic users and guarded cleanup."""

# The test dataset is loaded from the adjacent source directory; this verifier attaches
# actual services before exercising the existing desktop connection callbacks.
# pylint: disable=wrong-import-position,protected-access

from pathlib import Path
import json
import sys
import time
import tkinter as tk

from sqlalchemy import select

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))

from support_load import LoadDataset
from ticketing.application.runtime import Services
from ticketing.domain.access import AccountKind, Role
from ticketing.infrastructure.offline import OfflineDevice
from ticketing.infrastructure.tables import ROLE_GRANTS, TICKETS, USERS
from ticketing.ui import management as management_module
from ticketing.ui.workbench import Workbench


def main():
    """This is an automated simulated user walkthrough, not the five-human usability study."""
    services = Services.load(ROOT / "config.local.toml")
    data = LoadDataset(
        services.engine,
        services.store.privacy,
        event_count=2,
        user_count=4,
        ticket_count=8,
        purchase_count=4,
    )
    output = ROOT.parent / "evidence" / "complete-gui-walkthrough.json"
    report = {
        "date": "2026-11-30",
        "method": "real Tk callbacks and MySQL; synthetic data; hidden windows",
        "checks": [],
    }
    original_top = tk.Toplevel
    original_form = management_module.ask_form
    root = app = None
    errors = []

    class HiddenTop(original_top):
        """Do not open visible dialogs on the user's desktop during automation."""

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.withdraw()

    def finish():
        """Pump real events through chained workers instead of invoking success callbacks directly."""
        deadline = time.monotonic() + 12
        while app.runner.busy and time.monotonic() < deadline:
            root.update()
            time.sleep(0.005)
        root.update()
        assert not app.runner.busy, "UI worker did not finish"
        assert not errors, errors
        assert "操作失败" not in app.status.get(), app.status.get()

    def select_value(mapping, desired):
        return next(label for label, value in mapping.items() if value == desired)

    try:
        data.seed()
        with services.engine.begin() as connection:
            for event_id in data.event_ids:
                connection.execute(
                    ROLE_GRANTS.insert().values(
                        user_id=data.user_ids[0], role=Role.ORGANIZER, event_id=event_id
                    )
                )
            connection.execute(
                USERS.update()
                .where(USERS.c.id == data.user_ids[3])
                .values(account_kind=AccountKind.ADMINISTRATOR)
            )
        work = ROOT / "artifacts" / data.marker
        work.mkdir(parents=True, exist_ok=True)
        services.device = OfflineDevice(work / "gui-device.local.sqlite", services.store.privacy)
        tk.Toplevel = HiddenTop
        root = tk.Tk()
        root.withdraw()
        root.geometry("1180x860")
        root.report_callback_exception = lambda kind, value, _trace: errors.append(
            kind.__name__ + ":" + str(value)
        )
        app = Workbench(root, ROOT / "config.local.toml")
        app._services = services
        app.auth_page.form.load(
            {
                "username": data.marker + "_0",
                "password": "synthetic-load-fixture-not-a-real-account",
            }
        )
        app.auth_page.login()
        finish()
        assert str(app.session.user.id) == data.user_ids[0]
        assert not app.auth_page.form.values()["password"]
        report["checks"].append(
            "password GUI login, private password clear, organizer/checker/participant permissions"
        )

        app.editor.events.tree.selection_set(data.event_ids[0])
        app.editor.load_selected()
        finish()
        app.editor.sessions.tree.selection_set(data.session_ids[0])
        app.editor.filter_children()
        assert app.editor.data["id"] == data.event_ids[0]
        app.shop.refresh_events()
        finish()
        app.shop.form.variables["event"].set(select_value(app.shop.event_map, data.event_ids[0]))
        app.shop.load_sessions()
        finish()
        app.shop.form.variables["session"].set(
            select_value(app.shop.session_map, data.session_ids[0])
        )
        app.shop.load_availability()
        finish()
        app.shop.refresh_spectators()
        finish()
        app.shop.form.variables["spectator"].set(
            next(
                label
                for label, row in app.shop.spectator_map.items()
                if row["id"] == data.purchase_keys[0]
            )
        )
        app.shop.form.variables["type"].set(
            next(
                label
                for label, row in app.shop.type_map.items()
                if row["id"] == data.type_ids[0][1]
            )
        )
        app.shop.add_item()
        app.shop.submit()
        finish()
        assert app.orders.data["state"] == "pending_payment"
        app.orders.pay()
        finish()
        child = app.orders.data["tickets"][0]
        assert child["state"] == "registered" and child["price"] == 10
        report["checks"].append(
            "activity selection, spectator selection, cart submission, real service simulated payment"
        )

        app.tickets_page.refresh()
        finish()
        app.tickets_page.held.tree.selection_set(child["id"])
        app.tickets_page.qr()
        assert any(isinstance(widget, HiddenTop) for widget in root.winfo_children())
        app.checker.refresh()
        finish()
        app.checker.form.variables["session"].set(
            select_value(app.checker.session_map, data.session_ids[0])
        )
        app.checker.form.variables["credential"].set(child["credential"])
        app.checker.online()
        finish()
        assert "检票成功" in app.checker.result.cget("text")
        app.checker.form.variables["credential"].set(child["credential"])
        app.checker.online()
        finish()
        assert "重复扫描" in app.checker.result.cget("text")
        report["checks"].append(
            "owner QR image display, authorized online check-in, duplicate information"
        )

        app.checker.form.variables["session"].set(
            select_value(app.checker.session_map, data.session_ids[1])
        )
        app.checker.download()
        finish()
        bundle = next(
            row
            for row in app.checker.bundles.rows.values()
            if row["session_id"] == data.session_ids[1]
        )
        app.checker.bundles.tree.selection_set(bundle["id"])
        app.checker.simulate_network(False)
        app.checker.form.variables["credential"].set(data.credentials[1])
        app.checker.offline()
        finish()
        assert services.device.pending(data.user_ids[0])
        app.checker.sync()
        finish()
        assert not services.device.pending(data.user_ids[0])
        report["checks"].append(
            "offline bundle download, encrypted local scan, reconnect upload and acknowledgement"
        )

        app.editor.types.tree.selection_set(data.type_ids[0][1])

        def form(_parent, title, _fields):
            if title == "票种资料":
                return {
                    "name": "合成票种1",
                    "price": "15",
                    "capacity": "10000",
                    "zone": "不分区",
                    "enabled": "是",
                    "seat": "否",
                    "note": "合成界面规则",
                }
            return {"reason": "合成界面核心变更核对"}

        management_module.ask_form = form
        app.management.edit_type()
        app.management.submit()
        finish()
        assert app.editor.data["id"] == data.event_ids[0]
        report["checks"].append("guided core price-change submission and fresh activity reload")

        app.auth_page.form.load(
            {
                "username": data.marker + "_3",
                "password": "synthetic-load-fixture-not-a-real-account",
            }
        )
        app.auth_page.login()
        finish()
        assert app.session.user.account_kind == AccountKind.ADMINISTRATOR
        assert not any(isinstance(widget, HiddenTop) for widget in root.winfo_children())
        assert not app.tickets_page.held.rows and not app.orders.tickets.rows
        app.editor.events.tree.selection_set(data.event_ids[0])
        app.editor.load_selected()
        finish()
        app.editor.sessions.tree.selection_set(data.session_ids[0])
        app.editor.filter_children()
        app.management.refresh_changes()
        finish()
        change = next(
            row for row in app.management.changes.rows.values() if row["state"] == "pending"
        )
        app.management.changes.tree.selection_set(change["id"])
        app.management.decide_change("approve")
        finish()
        with services.engine.connect() as connection:
            assert (
                connection.execute(
                    select(TICKETS.c.paid_price).where(TICKETS.c.id == child["id"])
                ).scalar_one()
                == 10
            )
        report["checks"].append(
            "admin identity switch closes QR/private dialogs; approve core change preserves old quote"
        )

        app.reporting.capture_scope("event")
        app.reporting.roster()
        finish()
        assert app.reporting.roster_table.rows
        assert all("*" in row["phone"] for row in app.reporting.roster_table.rows.values())
        app.reporting.form.load({"sensitive": "管理员完整资料", "purpose": "合成界面核对完整资料"})
        app.reporting.roster()
        finish()
        assert all(
            row["phone"] == "13800000000" for row in app.reporting.roster_table.rows.values()
        )
        app.reporting.statistics()
        finish()
        assert any(row["ticket_type"] == "活动汇总" for row in app.reporting.stats.rows.values())
        app.reporting.reviews()
        finish()
        app.reporting.audit_form.load({"actor_user_id": data.user_ids[0]})
        app.reporting.logs()
        finish()
        assert app.reporting.audit.rows
        app.management.refresh_cancel()
        finish()
        app.management.refresh_refunds()
        finish()
        app.logout()
        finish()
        assert (
            app.session is None
            and not app.reporting.roster_table.rows
            and not app.reporting.audit.rows
        )
        report["checks"].append(
            "masked/authorized full roster, aggregate statistics, review/audit queries, logout data clear"
        )
        report["passed"] = True
        report["callback_errors"] = errors
    finally:
        management_module.ask_form = original_form
        if app:
            app.close()
        elif root:
            root.destroy()
        tk.Toplevel = original_top
        report["original_records_preserved"] = data.cleanup()
        services.engine.dispose()
        output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                "gui_passed": report["passed"],
                "scenarios": len(report["checks"]),
                "original_records_preserved": report["original_records_preserved"],
            }
        ),
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
