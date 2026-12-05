"""Check Tk thread boundaries and stale replies without opening visible windows."""

import threading
import time
import tkinter as tk
from decimal import Decimal
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from ticketing.ui.workbench import Workbench
from ticketing.application.context import ApplicationError, LoginSession
from ticketing.domain.access import User


def wait_for_worker(app: Workbench) -> None:
    """Pump Tk with a short bound, instead of calling a worker callback directly."""
    deadline = time.monotonic() + 4
    while app.runner.busy and time.monotonic() < deadline:
        app.root.update()
        time.sleep(0.005)
    assert not app.runner.busy


@pytest.fixture(name="desktop", scope="module")
def desktop_fixture(tmp_path_factory):
    """Use the actual one-root application lifecycle for both callback scenarios."""
    root = tk.Tk()
    root.withdraw()
    app = Workbench(root, tmp_path_factory.mktemp("desktop") / "missing.toml")
    try:
        yield app
    finally:
        app.close()


def test_worker_callback_runs_on_main_thread(desktop: Workbench) -> None:
    """The operation runs on a worker; its callback may safely update a StringVar."""
    app = desktop
    main_thread = threading.get_ident()
    observed = []

    def apply_result(worker_thread: int) -> None:
        observed.append((worker_thread, threading.get_ident()))
        app.status.set("回调完成")

    app.run(threading.get_ident, apply_result)
    wait_for_worker(app)
    assert observed[0][0] != main_thread and observed[0][1] == main_thread
    assert app.status.get() == "回调完成"


def test_reply_from_previous_login_is_discarded(desktop: Workbench) -> None:
    """Changing identity before a response arrives must prevent old data reappearing."""
    app = desktop
    observed = []
    app.run(lambda: "旧用户的私有数据", observed.append)
    app.runner.generation += 1
    wait_for_worker(app)
    assert not observed


def test_backend_receipt_is_shown_before_a_slow_operation_finishes(desktop: Workbench):
    """A worker acknowledgement must arrive within three seconds without claiming completion."""
    release = threading.Event()
    observed = []
    started = time.monotonic()
    desktop.run(lambda: release.wait(4), observed.append)
    try:
        while time.monotonic() - started < 2 and "后台已接收" not in desktop.status.get():
            desktop.root.update()
            time.sleep(0.005)
        assert "后台已接收" in desktop.status.get() and desktop.runner.busy and not observed
        assert time.monotonic() - started < 3
    finally:
        release.set()
        wait_for_worker(desktop)


def test_cart_retries_preserve_the_same_request(desktop: Workbench, monkeypatch) -> None:
    """Isolate client intent: a lost response must not silently generate another order UUID."""
    desktop.session = LoginSession(User(UUID(int=1), "ui-only"), "ui-only-not-a-server-session")
    dispatched = []
    monkeypatch.setattr(desktop, "run", lambda operation, success: dispatched.append(operation))
    shop = desktop.shop
    try:
        shop.session_data = {"id": str(uuid4()), "seats": []}
        shop.spectator_map = {"test": {"id": "a" * 64, "name": "测试"}}
        shop.type_map = {
            "type": {
                "id": str(uuid4()),
                "name": "测试票",
                "price": Decimal("10"),
                "seat_required": False,
            }
        }
        shop.form.set_choices("spectator", ("test",))
        shop.form.set_choices("type", ("type",))
        shop.add_item()
        shop.submit()
        original = shop.pending_request
        shop.submit()
        assert shop.pending_request is original and len(dispatched) == 2
        with pytest.raises(ApplicationError):
            shop.add_item()
        shop.new_cart()
        shop.add_item()
        shop.submit()
        assert shop.pending_request.request_id != original.request_id
    finally:
        shop.clear()
        desktop.session = None


def test_payment_retries_require_an_explicit_new_attempt(desktop: Workbench, monkeypatch) -> None:
    """Changing a result cannot mutate an already-sent payment request behind the user's back."""
    desktop.session = LoginSession(User(UUID(int=1), "ui-only"), "ui-only-not-a-server-session")
    monkeypatch.setattr(desktop, "run", lambda operation, success: None)
    page = desktop.orders
    try:
        page.data = {"id": str(uuid4())}
        page.pay()
        original = page.payment_request
        page.pay()
        assert page.payment_request is original
        page.form.variables["choice"].set("失败")
        with pytest.raises(ApplicationError):
            page.pay()
        page.new_payment()
        page.pay()
        assert page.payment_request.request_id != original.request_id
    finally:
        page.clear()
        page.form.variables["choice"].set("成功")
        desktop.session = None


def test_identical_scene_labels_do_not_hide_authorized_sessions(desktop: Workbench, monkeypatch):
    """Distinct sessions may share their venue and start time, so labels need a discriminator."""
    ids = [str(uuid4()), str(uuid4())]
    scenes = [
        {
            "id": identifier,
            "starts_at": datetime.now(timezone.utc),
            "city": "同城",
            "venue": "同场馆",
        }
        for identifier in ids
    ]
    monkeypatch.setattr(
        desktop, "_services", SimpleNamespace(checkins=SimpleNamespace(sessions=lambda _: scenes))
    )
    monkeypatch.setattr(desktop, "run", lambda operation, success: success(operation()))
    desktop.session = LoginSession(User(UUID(int=1), "ui-only"), "ui-only-not-a-server-session")
    try:
        desktop.checker.refresh()
        assert set(desktop.checker.session_map.values()) == set(ids)
    finally:
        desktop.checker.clear()
        desktop.session = None


def test_identical_ticket_type_labels_do_not_hide_types(desktop: Workbench, monkeypatch):
    """Names, prices and available stock are display values rather than unique business keys."""
    scene_id = str(uuid4())
    types = [
        {
            "id": str(uuid4()),
            "name": "同名票",
            "price": Decimal("10"),
            "available": 3,
            "seat_required": False,
        }
        for _ in range(2)
    ]
    monkeypatch.setattr(
        desktop,
        "_services",
        SimpleNamespace(
            booking=SimpleNamespace(
                session_detail=lambda *_: {"id": scene_id, "types": types, "seats": []}
            )
        ),
    )
    monkeypatch.setattr(desktop, "run", lambda operation, success: success(operation()))
    desktop.session = LoginSession(User(UUID(int=1), "ui-only"), "ui-only-not-a-server-session")
    try:
        desktop.shop.session_map = {"场次": scene_id}
        desktop.shop.form.set_choices("session", ("场次",))
        desktop.shop.load_availability()
        assert {row["id"] for row in desktop.shop.type_map.values()} == {row["id"] for row in types}
    finally:
        desktop.shop.clear()
        desktop.session = None
