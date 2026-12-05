"""Spectator/cart and order/payment pages; all submitted retries retain their request IDs."""

import tkinter as tk
from tkinter import ttk
from uuid import uuid4

from ticketing.application.booking import BookingItem, BookingRequest
from ticketing.application.context import ApplicationError
from ticketing.application.identities import SpectatorInput
from ticketing.application.payments import PaymentRequest
from ticketing.domain.orders import PaymentState
from ticketing.ui.widgets import FieldSpec, Form, RowTable, ScrollArea, ask_form


class ShopPage:  # pylint: disable=too-many-instance-attributes
    """The cart is immutable once first submitted, until the user explicitly starts another."""

    def __init__(self, app, parent) -> None:
        """Init."""
        self.app = app
        self.scroll = ScrollArea(parent)
        self.frame = self.scroll.frame
        body = self.scroll.body
        self.event_map, self.session_map, self.spectator_map, self.type_map, self.seat_map = (
            {},
            {},
            {},
            {},
            {},
        )
        self.session_data = None
        self.cart: list[dict] = []
        self.pending_request: BookingRequest | None = None
        self.form = Form(
            body,
            [
                FieldSpec("event", "公开活动", choices=("",)),
                FieldSpec("session", "场次", choices=("",)),
                FieldSpec("spectator", "观演人", choices=("",)),
                FieldSpec("type", "票种与当前可用名额", choices=("",)),
                FieldSpec("seat", "座位", "无需选座", ("无需选座",)),
            ],
        )
        self.form.frame.pack(fill="x")
        self.form.variables["type"].trace_add("write", lambda *_: self.filter_seats())
        toolbar = ttk.Frame(body)
        toolbar.pack(fill="x", pady=8)
        for label, command in (
            ("刷新公开活动", self.refresh_events),
            ("载入场次列表", self.load_sessions),
            ("查看票种和名额", self.load_availability),
            ("刷新观演人", self.refresh_spectators),
            ("新增模拟观演人", self.add_spectator),
        ):
            app.button(toolbar, label, command)
        self.spectators = RowTable(
            body,
            [
                ("name", "姓名", 130),
                ("document_masked", "证件（脱敏）", 240),
                ("phone_masked", "手机号（脱敏）", 180),
            ],
            3,
        )
        self.spectators.frame.pack(fill="x", pady=6)
        self.spectators.tree.configure(selectmode="extended")
        profile_buttons = ttk.Frame(body)
        profile_buttons.pack(fill="x", pady=4)
        app.button(profile_buttons, "以选中观演人确认本人模拟实名", self.verify_self)
        app.button(profile_buttons, "为选中观演人批量申请候补", self.join_waitlist)
        app.button(profile_buttons, "查看个人资料与提醒订阅", self.profile)
        buttons = ttk.Frame(body)
        buttons.pack(fill="x", pady=8)
        app.button(buttons, "加入本次清单", self.add_item)
        app.button(buttons, "移除选中项", self.remove_item)
        app.button(buttons, "提交整单 / 重试原请求", self.submit)
        app.button(buttons, "新建下单清单", self.new_cart)
        self.cart_table = RowTable(
            body,
            [
                ("name", "观演人", 160),
                ("type_name", "票种", 220),
                ("price", "确认价格", 130),
                ("seat_label", "座位", 130),
            ],
            5,
        )
        self.cart_table.frame.pack(fill="both", expand=True)
        ttk.Label(
            body,
            text="一次最多4张，限同一场次。提交后请保留原请求重试，或先在“我的订单”确认结果。\n"
            "这是模拟实名登记，不连接真实认证服务；演示证件可使用DEMO-开头的编号。",
            wraplength=1000,
        ).pack(anchor="w", pady=8)

    def refresh_events(self) -> None:
        """Public selection labels map to opaque IDs, without requiring users to copy UUIDs."""

        def loaded(rows):
            """Loaded."""
            self.event_map = {
                f"{row['name']} · {index + 1}": row["id"] for index, row in enumerate(rows)
            }
            self.form.set_choices("event", tuple(self.event_map))

        self.app.run(self.app.services.catalog.public_events, loaded)

    def load_sessions(self) -> None:
        """Resolve the currently chosen event again through its public detail endpoint."""
        event_id = self.event_map.get(self.form.values()["event"])
        if not event_id:
            raise ApplicationError("请先刷新并选择公开活动。")

        def loaded(data):
            """Loaded."""
            self.session_map = {
                f"{row['city']} / {row['venue']} · {index + 1}": row["id"]
                for index, row in enumerate(data["sessions"])
            }
            self.form.set_choices("session", tuple(self.session_map))

        self.app.run(lambda: self.app.services.catalog.public_detail(event_id), loaded)

    def load_availability(self) -> None:
        """Stock shown here is a snapshot; the service checks again inside the booking lock."""
        session_id = self.session_map.get(self.form.values()["session"])
        if not session_id:
            raise ApplicationError("请先载入并选择场次。")
        token = self.app.token

        def loaded(data):
            """Loaded."""
            self.session_data = data
            self.type_map = {
                f"{row['name']} · ¥{row['price']:.2f} · 可用{row['available']} · {index+1}": row
                for index, row in enumerate(data["types"])
            }
            self.form.set_choices("type", tuple(self.type_map))
            self.filter_seats()

        self.app.run(lambda: self.app.services.booking.session_detail(token, session_id), loaded)

    def filter_seats(self) -> None:
        """Never offer a seat outside the selected ticket type's region."""
        item = self.type_map.get(self.form.values()["type"])
        if not item or not item["seat_required"]:
            self.seat_map = {}
            self.form.set_choices("seat", ("无需选座",))
        else:
            self.seat_map = {
                row["label"]: row["id"]
                for row in self.session_data["seats"]
                if row["zone_id"] == item["zone_id"] and row["available"]
            }
            self.form.set_choices("seat", tuple(self.seat_map))

    def refresh_spectators(self) -> None:
        """Only linked, masked spectator data reaches the desktop."""
        token = self.app.token

        def loaded(rows):
            """Loaded."""
            self.spectators.load(rows)
            self.spectator_map = {
                f"{row['name']} · {row['document_masked']} · {index + 1}": row
                for index, row in enumerate(rows)
            }
            self.form.set_choices("spectator", tuple(self.spectator_map))

        self.app.run(lambda: self.app.services.identities.list(token), loaded)

    def add_spectator(self) -> None:
        """The raw inputs are used only by the registration worker, never a list/log widget."""
        data = ask_form(
            self.app.root,
            "新增模拟观演人",
            [
                FieldSpec("name", "姓名"),
                FieldSpec("document", "证件 / 演示编号", "DEMO-" + uuid4().hex),
                FieldSpec("phone", "手机号", "13800000000"),
            ],
        )
        if data:
            token = self.app.token
            draft = SpectatorInput(**data)
            self.app.run(
                lambda: self.app.services.identities.add(token, draft),
                lambda _: self.refresh_spectators(),
            )

    def add_item(self) -> None:
        """Any change after a submission requires an explicit new request, not a hidden new ID."""
        if self.pending_request:
            raise ApplicationError("清单已提交或结果待确认，请重试原请求，或确认订单后新建清单。")
        values = self.form.values()
        spectator = self.spectator_map.get(values["spectator"])
        item = self.type_map.get(values["type"])
        if not spectator or not item or not self.session_data:
            raise ApplicationError("请先选择观演人并载入票种名额。")
        if len(self.cart) >= 4:
            raise ApplicationError("一次下单最多4张。")
        if self.cart and self.cart[0]["session_id"] != self.session_data["id"]:
            raise ApplicationError("不能跨场次合并下单，请新建清单。")
        seat = self.seat_map.get(values["seat"]) if item["seat_required"] else None
        if item["seat_required"] and not seat:
            raise ApplicationError("该票种必须选择可用座位。")
        self.cart.append(
            {
                "id": str(len(self.cart)),
                "name": spectator["name"],
                "type_name": item["name"],
                "price": item["price"],
                "seat_label": values["seat"],
                "session_id": self.session_data["id"],
                "item": BookingItem(spectator["id"], item["id"], item["price"], seat),
            }
        )
        self.cart_table.load(self.cart)

    def verify_self(self) -> None:
        """A self-identity confirmation is separate from storing someone else's spectator data."""
        selected = self.spectator_map.get(self.form.values()["spectator"])
        if not selected:
            raise ApplicationError("请先选择本人的演示观演人资料。")
        values = ask_form(
            self.app.root, "本人模拟实名认证", [FieldSpec("nickname", "个人昵称", selected["name"])]
        )
        if values:
            token, key = self.app.token, selected["id"]
            self.app.run(
                lambda: self.app.services.identities.verify_self(token, key, values["nickname"]),
                lambda _: self.app.status.set("已确认本人模拟身份；此流程不对接真实实名认证渠道。"),
            )

    def join_waitlist(self) -> None:
        """The backend verifies sold-out state, global identity uniqueness and queue order."""
        values = self.form.values()
        person, item = self.spectator_map.get(values["spectator"]), self.type_map.get(
            values["type"]
        )
        if not person or not item or not self.session_data:
            raise ApplicationError("请先选择观演人并载入对应票种。")
        token, session_id = self.app.token, self.session_data["id"]
        keys = list(self.spectators.tree.selection()) or [person["id"]]
        names = {row["id"]: row["name"] for row in self.spectators.rows.values()}

        def loaded(rows):
            from ticketing.ui.widgets import show_text  # pylint: disable=import-outside-toplevel

            show_text(
                self.app.root,
                "批量候补受理结果",
                "\n".join(
                    names.get(row["identity_key"], "观演人") + "：" + row["message"] for row in rows
                ),
            )
            self.app.status.set("候补已逐人处理，可在“票据与候补”查看顺位；候补不占票额。")

        self.app.run(
            lambda: self.app.services.waitlist.join_many(token, session_id, item["id"], keys),
            loaded,
        )

    def profile(self) -> None:
        """Show only the current account's nickname, simulated verification and subscriptions."""
        token = self.app.token

        def operation():
            return (
                self.app.services.identities.profile(token),
                self.app.services.notifications.reminders(token),
            )

        def loaded(data):
            profile, reminders = data
            text = (
                "昵称："
                + profile["nickname"]
                + "\n模拟实名："
                + ("已确认" if profile["verified_at"] else "未确认")
            )
            text += "\n\n开售提醒（与报名、候补分开）：\n" + "\n".join(
                row["name"] + "：" + ("已订阅" if row["active"] else "已取消") for row in reminders
            )
            from ticketing.ui.widgets import show_text  # pylint: disable=import-outside-toplevel

            show_text(self.app.root, "个人资料与提醒", text)

        self.app.run(operation, loaded)

    def remove_item(self) -> None:
        """Removing a draft item is local; it never releases a committed ticket claim."""
        if self.pending_request:
            raise ApplicationError("已提交的清单不可直接修改，请先确认我的订单。")
        row = self.cart_table.selected()
        if row:
            self.cart.pop(int(row["id"]))
            for index, item in enumerate(self.cart):
                item["id"] = str(index)
            self.cart_table.load(self.cart)

    def submit(self) -> None:
        """Reuse the identical request object through success, timeout and manual retries."""
        if not self.cart:
            raise ApplicationError("请先添加至少一张票。")
        if self.pending_request is None:
            self.pending_request = BookingRequest(
                str(uuid4()), self.cart[0]["session_id"], tuple(row["item"] for row in self.cart)
            )
        token, request = self.app.token, self.pending_request
        self.app.run(
            lambda: self.app.services.booking.create_order(token, request),
            self.app.orders.open_order,
        )

    def new_cart(self) -> None:
        """An explicit action starts another submission without changing any old order."""
        self.cart, self.pending_request = [], None
        self.cart_table.load([])
        self.app.status.set("新清单已就绪；原订单可在我的订单中继续查询。")

    def clear(self) -> None:
        """Discard private data when switching logins."""
        self.new_cart()
        self.spectators.load([])
        self.event_map, self.session_map, self.spectator_map, self.type_map, self.seat_map = (
            {},
            {},
            {},
            {},
            {},
        )
        self.session_data = None
        for key in ("event", "session", "spectator", "type", "seat"):
            self.form.set_choices(key, ())


class OrdersPage:  # pylint: disable=too-many-instance-attributes
    """Original order recovery, simulated provider controls and private messages."""

    def __init__(self, app, parent) -> None:
        """Init."""
        self.app, self.data, self.payment_request = app, None, None
        self.scroll = ScrollArea(parent)
        self.frame = self.scroll.frame
        body = self.scroll.body
        toolbar = ttk.Frame(body)
        toolbar.pack(fill="x")
        app.button(toolbar, "刷新我的订单", self.refresh)
        app.button(toolbar, "载入选中订单", self.open_selected)
        app.button(toolbar, "检查当前订单超时", self.check_expiry)
        app.button(toolbar, "取消当前订单待支付收费票", self.cancel_pending)
        self.table = RowTable(
            body,
            [
                ("event_name", "活动", 260),
                ("state", "订单状态", 160),
                ("total_amount", "下单总额", 130),
                ("pay_deadline", "收费票付款截止", 180),
            ],
            3,
        )
        self.table.frame.pack(fill="x", pady=8)
        self.tickets = RowTable(
            body,
            [
                ("name", "观演人", 140),
                ("ticket_type_name", "票种", 170),
                ("state", "子票状态", 140),
                ("price", "成交价", 110),
                ("seat_label", "座位", 100),
            ],
            3,
        )
        self.tickets.frame.pack(fill="x")
        self.tickets.tree.bind("<<TreeviewSelect>>", lambda _: self.show_credential())
        self.credential = tk.StringVar(value="")
        ttk.Entry(body, textvariable=self.credential, state="readonly").pack(fill="x", pady=6)
        controls = ttk.Frame(body)
        controls.pack(fill="x", pady=6)
        app.button(controls, "复制选中票据当前凭证", self.copy_credential)
        app.button(controls, "新建支付尝试", self.new_payment)
        self.form = Form(
            body,
            [
                FieldSpec("choice", "本次模拟支付结果", "成功", ("成功", "失败", "取消")),
                FieldSpec("defer", "延迟处理回调", "否", ("否", "是")),
                FieldSpec("refund", "异常退款模拟结果", "成功", ("成功", "失败")),
            ],
        )
        self.form.frame.pack(fill="x")
        payment_buttons = ttk.Frame(body)
        payment_buttons.pack(fill="x", pady=4)
        app.button(payment_buttons, "提交 / 重试本次模拟支付", self.pay)
        app.button(payment_buttons, "处理选中支付回调", self.deliver)
        app.button(payment_buttons, "重试选中支付的异常退款", self.retry_refund)
        self.payments = RowTable(
            body,
            [
                ("provider_transaction_id", "模拟支付流水", 290),
                ("state", "结果", 160),
                ("amount", "金额", 120),
                ("paid_at", "实际付款时间", 180),
            ],
            3,
        )
        self.payments.frame.pack(fill="x", pady=6)
        self.refunds = RowTable(
            body,
            [("amount", "异常退款金额", 150), ("state", "退款结果", 130), ("reason", "原因", 600)],
            2,
        )
        self.refunds.frame.pack(fill="x", pady=6)
        message_buttons = ttk.Frame(body)
        message_buttons.pack(fill="x")
        app.button(message_buttons, "刷新我的消息", self.messages)
        app.button(message_buttons, "标记选中消息已读", self.mark_read)
        app.button(message_buttons, "模拟推送成功", lambda: self.push(True))
        app.button(message_buttons, "模拟推送失败", lambda: self.push(False))
        self.notices = RowTable(
            body,
            [
                ("subject", "站内消息", 200),
                ("body", "内容", 600),
                ("is_read", "已读", 80),
                ("push_state", "模拟推送", 130),
            ],
            3,
        )
        self.notices.frame.pack(fill="both", expand=True)

    def refresh(self) -> None:
        """Loading a different order does not create a payment attempt."""
        token = self.app.token
        self.app.run(lambda: self.app.services.booking.list_orders(token), self.table.load)

    def open_selected(self) -> None:
        """The service rejects another buyer's order even if its ID was guessed."""
        row = self.table.selected()
        if row:
            self.open_order(row["id"])

    def open_order(self, order_id: str) -> None:
        """A successful cart submission loads the same committed order through a fresh query."""
        token = self.app.token
        self.app.tabs.select(self.frame)

        def loaded(data):
            """Loaded."""
            if self.data and self.data["id"] != data["id"]:
                self.payment_request = None
            self.data = data
            self.tickets.load(data["tickets"])
            self.payments.load(data["payments"])
            self.refunds.load(data["refunds"])
            self.credential.set("")
            self.app.status.set(
                f"订单已载入，异常退款记录{len(data['refunds'])}笔；收费票期限不因重试延长。"
            )

        self.app.run(lambda: self.app.services.booking.order_detail(token, order_id), loaded)

    def current_id(self) -> str:
        """Use the loaded order, not a newly selected but unloaded list row."""
        if self.data is None:
            raise ApplicationError("请先载入订单。")
        return self.data["id"]

    def show_credential(self) -> None:
        """Pending/cancelled tickets do not invent credentials for display."""
        row = self.tickets.selected()
        self.credential.set(row.get("credential", "") if row else "")

    def copy_credential(self) -> None:
        """Clipboard export is an explicit action by the authorized current holder."""
        if not self.credential.get():
            raise ApplicationError("选中票据没有当前有效凭证。")
        self.app.root.clipboard_clear()
        self.app.root.clipboard_append(self.credential.get())
        self.app.status.set("当前检票凭证已复制；也可在“票据与候补”显示二维码。")

    def new_payment(self) -> None:
        """An uncertain prior attempt can still be recovered from its existing payment row."""
        self.payment_request = None
        self.app.status.set("已开始新的支付尝试，请先核对原支付流水状态。")

    def pay(self) -> None:
        """A repeated click preserves the original payment request ID and expected result."""
        order_id, token, values = self.current_id(), self.app.token, self.form.values()
        choice = {
            "成功": PaymentState.SUCCEEDED,
            "失败": PaymentState.FAILED,
            "取消": PaymentState.CANCELLED,
        }[values["choice"]]
        if self.payment_request is None:
            self.payment_request = PaymentRequest(
                str(uuid4()), order_id, choice, values["defer"] == "是"
            )
        elif (
            self.payment_request.order_id != order_id
            or self.payment_request.choice != choice
            or self.payment_request.defer_result != (values["defer"] == "是")
        ):
            raise ApplicationError("本次支付请求已固定，请核对流水后点击“新建支付尝试”。")
        request = self.payment_request
        self.app.run(
            lambda: self.app.services.payments.simulate(token, request),
            lambda _: self.open_order(order_id),
        )

    def deliver(self) -> None:
        """The selected stored provider result is applied; forms cannot alter its paidAt."""
        row = self.payments.selected()
        if not row:
            raise ApplicationError("请选择支付流水。")
        order_id, token = self.current_id(), self.app.token
        success = self.form.values()["refund"] == "成功"
        self.app.run(
            lambda: self.app.services.payments.deliver(token, row["id"], refund_success=success),
            lambda _: self.open_order(order_id),
        )

    def retry_refund(self) -> None:
        """Only the same anomaly refund key can be retried; amount/account cannot be edited."""
        row = self.payments.selected()
        if not row:
            raise ApplicationError("请选择有异常退款的支付流水。")
        order_id, token = self.current_id(), self.app.token
        success = self.form.values()["refund"] == "成功"
        self.app.run(
            lambda: self.app.services.payments.simulate_refund(token, row["id"], success=success),
            lambda _: self.open_order(order_id),
        )

    def check_expiry(self) -> None:
        """The interface does not expose a fast-forward server clock."""
        token, order_id = self.app.token, self.current_id()
        self.app.run(
            lambda: self.app.services.payments.check_expiry(token, order_id),
            lambda _: self.open_order(order_id),
        )

    def messages(self) -> None:
        """Messages are filtered by the authenticated recipient in the service."""
        token = self.app.token
        self.app.run(lambda: self.app.services.notifications.messages(token), self.notices.load)

    def mark_read(self) -> None:
        """Read markers are recipient-scoped and cannot reveal another user's notice."""
        row, token = self.notices.selected(), self.app.token
        if row:
            self.app.run(
                lambda: self.app.services.notifications.mark_read(token, row["id"]),
                lambda _: self.messages(),
            )

    def push(self, success: bool) -> None:
        """This exercises the simulated channel; the station message remains durable on failure."""
        row, token = self.notices.selected(), self.app.token
        if row:
            self.app.run(
                lambda: self.app.services.notifications.simulate_push(
                    token, row["id"], success=success
                ),
                lambda _: self.messages(),
            )

    def cancel_pending(self) -> None:
        """Only unpaid paid children are cancelled; registered free tickets are retained."""
        token, order_id = self.app.token, self.current_id()
        self.app.run(
            lambda: self.app.services.refunds.cancel_pending(token, order_id),
            lambda _: self.open_order(order_id),
        )

    def clear(self) -> None:
        """Do not retain credentials or another account's orders after logout."""
        self.data, self.payment_request = None, None
        self.credential.set("")
        for table in (self.table, self.tickets, self.payments, self.refunds, self.notices):
            table.load([])
