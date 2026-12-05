"""Participant tickets, true QR images, waitlists, refund results and transfer history."""

from io import BytesIO
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, ttk
from uuid import uuid4

from PIL import Image, ImageTk

from ticketing.application.context import ApplicationError
from ticketing.infrastructure.qrcodes import encode_png
from ticketing.ui.widgets import FieldSpec, RowTable, ScrollArea, ask_form, STATUS_NAMES


class TicketsPage:
    """Every operation targets a selected child ticket, not every ticket in an order."""

    def __init__(self, app, parent):
        """Init."""
        self.app = app
        self.scroll = ScrollArea(parent)
        self.frame, body = self.scroll.frame, self.scroll.body
        self.refund_request = None
        toolbar = ttk.Frame(body)
        toolbar.pack(fill="x")
        app.button(toolbar, "刷新我的票据、候补及转赠", self.refresh)
        self.held = RowTable(
            body,
            [
                ("event_name", "活动", 200),
                ("name", "观演人", 130),
                ("ticket_type_name", "票种", 150),
                ("state", "状态", 130),
                ("price", "价格", 90),
                ("seat_label", "座位", 110),
            ],
            4,
        )
        self.held.tree.configure(selectmode="extended")
        self.held.frame.pack(fill="x", pady=6)
        toolbar = ttk.Frame(body)
        toolbar.pack(fill="x")
        for label, action in (
            ("显示 / 保存电子票二维码", self.qr),
            ("取消免费报名", self.cancel_free),
            ("申请选中收费票退票", self.request_refund),
            ("开始新退票申请", self.new_refund),
            ("转赠 / 原路转回", self.transfer),
        ):
            app.button(toolbar, label, action)
        ttk.Label(body, text="可按Ctrl多选收费票一起申请退票；退款仍回原购买支付账户。").pack(
            anchor="w"
        )
        self.refunds = RowTable(
            body,
            [
                ("kind", "退款类别", 120),
                ("amount", "应退金额", 100),
                ("state", "退款状态", 110),
                ("original_account", "原支付账户", 280),
                ("reason", "原因", 270),
            ],
            3,
        )
        self.refunds.frame.pack(fill="x", pady=6)
        toolbar = ttk.Frame(body)
        toolbar.pack(fill="x")
        app.button(toolbar, "模拟退款成功 / 取消退款重试", lambda: self.simulate_refund(True))
        app.button(toolbar, "模拟退款失败", lambda: self.simulate_refund(False))
        app.button(toolbar, "投递已保存退款结果", self.deliver_refund)
        self.waits = RowTable(
            body,
            [
                ("sequence", "候补顺位", 100),
                ("display_name", "观演人", 150),
                ("type_name", "票种", 180),
                ("state", "候补状态", 120),
            ],
            3,
        )
        self.waits.frame.pack(fill="x", pady=6)
        self.waits.status_names = {**STATUS_NAMES, "withdrawn": "已退出候补"}
        toolbar = ttk.Frame(body)
        toolbar.pack(fill="x")
        app.button(toolbar, "退出选中候补", self.withdraw_wait)
        self.transfers = RowTable(
            body,
            [
                ("state", "转赠状态", 120),
                ("is_return", "是否原路转回", 120),
                ("expires_at", "接收截止（北京时间）", 200),
                ("created_at", "发起时间", 180),
            ],
            3,
        )
        self.transfers.frame.pack(fill="x", pady=6)
        self.transfers.status_names = {
            **STATUS_NAMES,
            "withdrawn": "已撤回",
            "rejected": "已拒绝",
            "accepted": "已接收",
        }
        toolbar = ttk.Frame(body)
        toolbar.pack(fill="x")
        for label, action in (("接收", "accept"), ("拒绝", "reject"), ("撤回", "withdraw")):
            app.button(toolbar, label, lambda value=action: self.decide_transfer(value))

    def refresh(self):
        """Refresh."""
        token, services = self.app.token, self.app.services

        def operation():
            """Operation."""
            return (
                services.booking.held_tickets(token),
                services.refunds.list(token),
                services.waitlist.list(token),
                services.transfers.list(token),
            )

        def loaded(data):
            """Loaded."""
            for table, rows in zip((self.held, self.refunds, self.waits, self.transfers), data):
                table.load(rows)

        self.app.run(operation, loaded)

    @staticmethod
    def selected(table):
        """Selected."""
        row = table.selected()
        if row is None:
            raise ApplicationError("请先选中对应记录。")
        return row

    def change(self, operation):
        """Change."""
        self.app.run(operation, lambda _: self.refresh())

    def cancel_free(self):
        """Cancel free."""
        ticket_id, token = self.selected(self.held)["id"], self.app.token
        self.change(lambda: self.app.services.refunds.cancel_free(token, ticket_id))

    def new_refund(self):
        """New refund."""
        self.refund_request = None
        self.app.status.set("新退票申请已就绪，请选择子票；不会改变已经提交的退款。")

    def request_refund(self):
        """Request refund."""
        ids = sorted(self.held.tree.selection())
        if not ids:
            raise ApplicationError("请先选择需要退票的收费子票。")
        if self.refund_request is None:
            self.refund_request = (str(uuid4()), ids)
        if self.refund_request[1] != ids:
            raise ApplicationError("原退票申请结果尚需核对；选择其他票时请先开始新申请。")
        request_id, token = self.refund_request[0], self.app.token
        self.change(lambda: self.app.services.refunds.request(token, ids, request_id))

    def simulate_refund(self, success):
        """Simulate refund."""
        row, token = self.selected(self.refunds), self.app.token
        if row["kind"] is None:
            payment_id = row["payment_id"]
            self.change(
                lambda: self.app.services.payments.simulate_refund(
                    token, payment_id, success=success
                )
            )
        else:
            refund_id = row["id"]
            self.change(
                lambda: self.app.services.refunds.simulate(token, refund_id, success=success)
            )

    def deliver_refund(self):
        """Deliver refund."""
        refund_id, token = self.selected(self.refunds)["id"], self.app.token
        self.change(lambda: self.app.services.refunds.deliver(token, refund_id))

    def withdraw_wait(self):
        """Withdraw wait."""
        entry_id, token = self.selected(self.waits)["id"], self.app.token
        self.change(lambda: self.app.services.waitlist.withdraw(token, entry_id))

    def transfer(self):
        """Transfer."""
        ticket_id = self.selected(self.held)["id"]
        data = ask_form(self.app.root, "转赠或转回原购买者", [FieldSpec("recipient", "接收账号")])
        if data:
            token, username = self.app.token, data["recipient"]
            self.change(lambda: self.app.services.transfers.request(token, ticket_id, username))

    def decide_transfer(self, action):
        """Decide transfer."""
        transfer_id, token = self.selected(self.transfers)["id"], self.app.token
        self.change(lambda: self.app.services.transfers.decide(token, transfer_id, action))

    def qr(self):
        """Qr."""
        row = self.selected(self.held)
        content = encode_png(row["credential"])
        window = tk.Toplevel(self.app.root)
        window.title("当前电子票二维码")
        image = ImageTk.PhotoImage(Image.open(BytesIO(content)))
        label = ttk.Label(window, image=image)
        label.image = image
        label.pack(padx=20, pady=15)
        ttk.Label(window, text=f"{row['event_name']} · {row['name']} · {row['seat_label']}").pack(
            padx=20
        )

        def save():
            """Save."""
            filename = filedialog.asksaveasfilename(
                parent=window,
                defaultextension=".png",
                initialfile="电子票.png",
                filetypes=[("PNG图片", "*.png")],
            )
            if filename:
                Path(filename).write_bytes(content)

        ttk.Button(window, text="保存二维码", command=save).pack(pady=12)

    def clear(self):
        """Clear."""
        self.refund_request = None
        for table in (self.held, self.refunds, self.waits, self.transfers):
            table.load([])
