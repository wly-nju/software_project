"""Guided catalog edits, whole-change review, cancellation and frozen refund batches."""

from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from tkinter import filedialog, ttk
from uuid import uuid4

from ticketing.application.context import ApplicationError
from ticketing.domain.catalog import EventStatus
from ticketing.domain.common import utc_now
from ticketing.ui.widgets import FieldSpec, RowTable, ScrollArea, ask_form, display_time, parse_time


class ManagementPage:
    """Prepare readable field changes; no SQL, UUID copying or JSON editing is required."""

    def __init__(self, app, parent):
        """Init."""
        self.app, self.payload, self.pending_ref = app, {}, None
        self.scroll = ScrollArea(parent)
        self.frame, body = self.scroll.frame, self.scroll.body
        ttk.Label(
            body,
            text="先在“活动管理”载入活动，并选中要修改的场次、票种、区域或座位。\n"
            "已发布核心变更须整体提交重审；审核期间及驳回后暂停新售票，原待支付订单期限保留。",
            wraplength=1000,
        ).pack(anchor="w", pady=8)
        for actions in [
            (
                ("修改活动名称/分类", self.edit_basics),
                ("编辑选中场次", self.edit_session),
                ("新增场次", self.add_session),
                ("编辑选中票种", self.edit_type),
                ("新增票种", lambda: self.edit_type(True)),
            ),
            (
                ("编辑区域容量", self.edit_zone),
                ("新增区域", self.add_zone),
                ("编辑座位", self.edit_seat),
                ("新增座位", self.add_seat),
                ("删除选中票种", lambda: self.remove("remove_types", self.app.editor.types)),
                ("删除选中座位", lambda: self.remove("remove_seats", self.app.editor.seats)),
                ("删除选中场次", lambda: self.remove("remove_sessions", self.app.editor.sessions)),
            ),
            (
                ("提交修改", self.submit),
                ("清空本次修改", self.clear_proposal),
                ("编辑文案与介绍", self.copy),
                ("上传宣传图", self.image),
            ),
        ]:
            toolbar = ttk.Frame(body)
            toolbar.pack(fill="x", pady=3)
            for label, command in actions:
                app.button(toolbar, label, command)
        self.proposals = RowTable(
            body, [("section", "修改部分", 180), ("summary", "本次修改", 730)], 3
        )
        self.proposals.frame.pack(fill="x", pady=6)
        toolbar = ttk.Frame(body)
        toolbar.pack(fill="x")
        app.button(toolbar, "刷新本活动核心变更", self.refresh_changes)
        for label, action in (
            ("通过变更", "approve"),
            ("驳回变更", "reject"),
            ("放弃并恢复原售票", "abandon"),
        ):
            app.button(toolbar, label, lambda value=action: self.decide_change(value))
        self.changes = RowTable(
            body,
            [
                ("state", "变更阶段", 120),
                ("reason", "原因", 600),
                ("review_reason", "审核意见", 250),
            ],
            3,
        )
        self.changes.frame.pack(fill="x", pady=6)
        toolbar = ttk.Frame(body)
        toolbar.pack(fill="x")
        for label, command in (
            ("申请取消选中场次", lambda: self.cancel(False)),
            ("申请取消整个活动", lambda: self.cancel(True)),
            ("刷新取消申请与退款批次", self.refresh_cancel),
            ("批准取消", lambda: self.decide_cancel(True)),
            ("驳回取消", lambda: self.decide_cancel(False)),
            ("管理员直接取消场次", lambda: self.cancel(False, True)),
        ):
            app.button(toolbar, label, command)
        self.cancellations = RowTable(
            body, [("reason", "取消原因", 600), ("state", "审批状态", 150)], 3
        )
        self.cancellations.frame.pack(fill="x", pady=6)
        self.batches = RowTable(
            body,
            [
                ("reason", "取消原因", 390),
                ("checked_ratio", "已检票退款比例%", 150),
                ("frozen_at", "批次冻结时间", 190),
                ("adjustment_reason", "比例调整原因", 200),
            ],
            3,
        )
        self.batches.frame.pack(fill="x")
        toolbar = ttk.Frame(body)
        toolbar.pack(fill="x", pady=5)
        app.button(toolbar, "调整未启动批次比例", self.set_ratio)
        app.button(toolbar, "启动批次并冻结比例", self.start_batch)
        app.button(toolbar, "演出结束后标记缺席", self.absent)
        self.refunds = RowTable(
            body,
            [
                ("kind", "退款类型", 120),
                ("amount", "应退金额", 120),
                ("state", "结果", 120),
                ("reason", "原因", 500),
            ],
            3,
        )
        self.refunds.frame.pack(fill="x", pady=6)
        toolbar = ttk.Frame(body)
        toolbar.pack(fill="x")
        app.button(toolbar, "刷新平台退款", self.refresh_refunds)
        app.button(toolbar, "模拟退款成功 / 失败后重试", lambda: self.refund(True))
        app.button(toolbar, "模拟退款失败", lambda: self.refund(False))

    def capture(self):
        """Capture."""
        ref = self.app.editor.ref()
        if self.pending_ref and self.pending_ref.id != ref.id:
            raise ApplicationError("本次修改属于另一个活动，请先提交或清空。")
        if self.pending_ref is None:
            self.pending_ref = ref
        return ref

    def append(self, section, value):
        """Append."""
        self.capture()
        if isinstance(value, dict) and section not in {"event", "metadata", "venue_capacities"}:
            rows = self.payload.setdefault(section, [])
            rows[:] = [row for row in rows if row.get("id") != value.get("id")]
            rows.append(value)
        elif isinstance(value, dict):
            self.payload.setdefault(section, {}).update(value)
        else:
            self.payload.setdefault(section, []).append(value)
        names = {
            "event": "活动基本资料",
            "sessions": "场次安排",
            "ticket_types": "票种与容量",
            "zones": "区域",
            "seats": "座位",
            "remove_types": "删除票种",
            "remove_seats": "删除座位",
            "remove_sessions": "删除场次",
            "venue_capacities": "场馆容量",
        }
        self.proposals.load(
            [
                {
                    "id": key,
                    "section": names.get(key, key),
                    "summary": f"已填写{len(values)}项；提交时整体核对权限、占位和容量。",
                }
                for key, values in self.payload.items()
            ]
        )

    @staticmethod
    def selected(table):
        """Selected."""
        row = table.selected()
        if not row:
            raise ApplicationError("请先在活动管理页面选中对应资料。")
        return row

    def edit_basics(self):
        """Edit basics."""
        data = self.app.editor.data
        self.capture()
        values = ask_form(
            self.app.root,
            "修改活动基本资料",
            [
                FieldSpec("name", "活动名称", data["name"]),
                FieldSpec("category", "活动分类", data["category"]),
            ],
        )
        if values:
            self.append("event", values)

    def session_form(self, row):
        """Session form."""
        return ask_form(
            self.app.root,
            "场次安排",
            [
                FieldSpec("city", "城市", row["city"]),
                FieldSpec("venue", "场地", row["venue"]),
                FieldSpec("capacity", "场次容量", str(row["capacity"])),
                FieldSpec(
                    "venue_capacity",
                    "场馆实际总容量",
                    str(row.get("venue_capacity", row["capacity"])),
                ),
                *[
                    FieldSpec(key, label + "（北京时间）", display_time(row[key]))
                    for key, label in (
                        ("starts_at", "开演时间"),
                        ("ends_at", "结束时间"),
                        ("sales_opens_at", "报名开始"),
                        ("sales_closes_at", "报名截止"),
                    )
                ],
                FieldSpec(
                    "waitlist_enabled",
                    "开启候补",
                    "是" if row.get("waitlist_enabled") else "否",
                    ("是", "否"),
                ),
                FieldSpec(
                    "transfer_enabled",
                    "开启转赠",
                    "是" if row.get("transfer_enabled") else "否",
                    ("是", "否"),
                ),
            ],
        )

    def queue_session(self, row, values):
        """Queue session."""
        identifier = row["id"]
        venue = int(values.pop("venue_capacity"))
        values["capacity"] = int(values["capacity"])
        for key in ("waitlist_enabled", "transfer_enabled"):
            values[key] = values[key] == "是"
        for key in ("starts_at", "ends_at", "sales_opens_at", "sales_closes_at"):
            values[key] = parse_time(values[key]).isoformat()
        self.append("sessions", {"id": identifier, **values})
        self.append("venue_capacities", {identifier: venue})

    def edit_session(self):
        """Edit session."""
        row = self.selected(self.app.editor.sessions)
        values = self.session_form(row)
        if values:
            self.queue_session(row, values)

    def add_session(self):
        """Add session."""
        now = utc_now()
        row = {
            "id": str(uuid4()),
            "city": "南京",
            "venue": "",
            "capacity": 100,
            "starts_at": now + timedelta(days=14),
            "ends_at": now + timedelta(days=14, hours=2),
            "sales_opens_at": now + timedelta(days=1),
            "sales_closes_at": now + timedelta(days=13),
        }
        values = self.session_form(row)
        if values:
            ticket = ask_form(
                self.app.root,
                "新场次首个票种",
                [
                    FieldSpec("name", "票种名称", "普通票"),
                    FieldSpec("price", "价格（免费填0）", "0"),
                ],
            )
            if ticket:
                self.queue_session(row, values)
                self.append(
                    "ticket_types",
                    {
                        "id": str(uuid4()),
                        "session_id": row["id"],
                        "name": ticket["name"],
                        "price": str(Decimal(ticket["price"])),
                        "capacity": values["capacity"],
                        "rules": {"description": "标准实名与退票规则"},
                    },
                )

    def edit_type(self, new=False):
        """Edit type."""
        session = self.app.editor.selected_session()
        row = {} if new else self.selected(self.app.editor.types)
        zones = [
            item for item in self.app.editor.data["zones"] if item["session_id"] == session["id"]
        ]
        mapping = {"不分区": None, **{item["name"]: item["id"] for item in zones}}
        default_zone = next(
            (name for name, identifier in mapping.items() if identifier == row.get("zone_id")),
            "不分区",
        )
        values = ask_form(
            self.app.root,
            "票种资料",
            [
                FieldSpec("name", "票种名称", row.get("name", "普通票")),
                FieldSpec("price", "价格", str(row.get("price", "0"))),
                FieldSpec("capacity", "容量", str(row.get("capacity", 1))),
                FieldSpec("zone", "区域", default_zone, tuple(mapping)),
                FieldSpec(
                    "enabled", "继续售票", "是" if row.get("enabled", True) else "否", ("是", "否")
                ),
                FieldSpec(
                    "seat",
                    "需要选座",
                    "是" if row.get("rules", {}).get("seat_required") else "否",
                    ("是", "否"),
                ),
                FieldSpec(
                    "note",
                    "规则说明",
                    row.get("rules", {}).get("description", "标准实名与阶梯退票规则"),
                ),
            ],
        )
        if values:
            self.append(
                "ticket_types",
                {
                    "id": str(uuid4()) if new else row["id"],
                    "session_id": session["id"],
                    "name": values["name"],
                    "price": str(Decimal(values["price"])),
                    "capacity": int(values["capacity"]),
                    "zone_id": mapping[values["zone"]],
                    "enabled": values["enabled"] == "是",
                    "rules": {
                        **row.get("rules", {}),
                        "description": values["note"],
                        "seat_required": values["seat"] == "是",
                    },
                },
            )

    def edit_zone(self):
        """Edit zone."""
        row = self.selected(self.app.editor.zones)
        values = ask_form(
            self.app.root,
            "区域资料",
            [
                FieldSpec("name", "区域名称", row["name"]),
                FieldSpec("capacity", "区域容量", str(row["capacity"])),
            ],
        )
        if values:
            self.append(
                "zones",
                {"id": row["id"], "name": values["name"], "capacity": int(values["capacity"])},
            )

    def edit_seat(self):
        """Edit seat."""
        row = self.selected(self.app.editor.seats)
        values = ask_form(self.app.root, "座位资料", [FieldSpec("label", "座位编号", row["label"])])
        if values:
            self.append("seats", {"id": row["id"], **values})

    def remove(self, section, table):
        """Remove."""
        self.append(section, self.selected(table)["id"])

    def submit(self):
        """Submit."""
        if not self.payload or self.pending_ref is None:
            raise ApplicationError("请先填写本次修改。")
        token, ref, payload = self.app.token, self.pending_ref, self.payload
        if self.app.editor.data["status"] == EventStatus.PUBLISHED:
            values = ask_form(self.app.root, "提交整体核心变更", [FieldSpec("reason", "变更原因")])
            if not values:
                return
            reason = (values or {}).get("reason", "")
        else:
            reason = None

        def operation():
            """Dispatch the complete prepared change through the required review path."""
            if reason is not None:
                return self.app.services.changes.request(token, ref, payload, reason)
            return self.app.services.changes.apply_draft(token, ref, payload)

        def done(_):
            """Done."""
            self.clear_proposal()
            self.app.editor.load(ref.id)

        self.app.run(operation, done)

    def clear_proposal(self):
        """Clear proposal."""
        self.payload, self.pending_ref = {}, None
        self.proposals.load([])

    def copy(self):
        """Copy."""
        ref = self.app.editor.ref()
        current = self.app.editor.data.get("metadata", {})
        values = ask_form(
            self.app.root,
            "非核心文案资料",
            [
                FieldSpec(key, label, current.get(key, ""))
                for key, label in (
                    ("hosts", "主承办方"),
                    ("artists", "艺人介绍"),
                    ("traffic", "交通指引"),
                    ("notice", "观演须知"),
                )
            ],
        )
        if values:
            token = self.app.token
            if self.app.editor.data["status"] == EventStatus.PUBLISHED and values[
                "hosts"
            ] != current.get("hosts", ""):
                self.append("metadata", values)
                self.app.status.set("主承办方更改已加入本次核心变更，请提交整体审核。")
                return
            if self.app.editor.data["status"] == EventStatus.PUBLISHED:
                values.pop("hosts")
            self.app.run(
                lambda: self.app.services.changes.metadata(token, ref, values),
                lambda _: self.app.editor.load(ref.id),
            )

    def image(self):
        """Image."""
        ref, token = self.app.editor.ref(), self.app.token
        filename = filedialog.askopenfilename(
            parent=self.app.root, filetypes=[("宣传图片", "*.png *.jpg *.jpeg")]
        )
        if filename:
            self.app.run(
                lambda: self.app.services.changes.upload_image(
                    token, ref, Path(filename).read_bytes(), "活动宣传图"
                ),
                lambda _: self.app.editor.load(ref.id),
            )

    def refresh_changes(self):
        """Refresh changes."""
        ref, token = self.app.editor.ref(), self.app.token
        self.app.run(lambda: self.app.services.changes.list(token, ref.id), self.changes.load)

    def decide_change(self, action):
        """Decide change."""
        identifier, token = self.selected(self.changes)["id"], self.app.token
        reason = ""
        if action != "abandon":
            values = ask_form(self.app.root, "核心变更审批", [FieldSpec("reason", "审核意见")])
            if values is None:
                return
            reason = (values or {}).get("reason", "")

        def operation():
            """Review or abandon one selected request; role checks remain in the service."""
            if action == "abandon":
                return self.app.services.changes.abandon(token, identifier)
            return self.app.services.changes.decide(token, identifier, action == "approve", reason)

        self.app.run(operation, lambda _: self.refresh_changes())

    def add_zone(self):
        """New regions are validated together with the proposed session capacity."""
        session_id = self.app.editor.selected_session()["id"]
        values = ask_form(
            self.app.root,
            "新增区域",
            [FieldSpec("name", "区域名称"), FieldSpec("capacity", "区域容量", "1")],
        )
        if values:
            self.append(
                "zones",
                {
                    "id": str(uuid4()),
                    "session_id": session_id,
                    "name": values["name"],
                    "capacity": int(values["capacity"]),
                },
            )

    def add_seat(self):
        """A new seat belongs to the selected region in this activity."""
        zone = self.selected(self.app.editor.zones)
        values = ask_form(self.app.root, "新增座位", [FieldSpec("label", "座位编号")])
        if values:
            self.append(
                "seats",
                {
                    "id": str(uuid4()),
                    "session_id": zone["session_id"],
                    "zone_id": zone["id"],
                    "label": values["label"],
                },
            )

    def cancel(self, whole, direct=False):
        """Cancel."""
        ref, token = self.app.editor.ref(), self.app.token
        session_id = None if whole else self.app.editor.selected_session()["id"]
        values = ask_form(
            self.app.root,
            "取消活动" if whole else "取消场次",
            [
                FieldSpec("reason", "具体取消原因"),
                FieldSpec("cause", "原因类别", "主办方原因", ("主办方原因", "其他原因")),
            ],
        )
        if values:
            cause = "organizer" if values["cause"] == "主办方原因" else "other"
            method = (
                self.app.services.cancellations.direct
                if direct
                else self.app.services.cancellations.request
            )
            self.app.run(
                lambda: method(token, ref.id, session_id, values["reason"], cause),
                lambda _: self.refresh_cancel(),
            )

    def refresh_cancel(self):
        """Refresh cancel."""
        token = self.app.token

        def loaded(data):
            """Loaded."""
            self.cancellations.load(data["requests"])
            self.batches.load(data["batches"])

        self.app.run(lambda: self.app.services.cancellations.list(token), loaded)

    def decide_cancel(self, approve):
        """Decide cancel."""
        identifier, token = self.selected(self.cancellations)["id"], self.app.token
        values = ask_form(self.app.root, "取消审批", [FieldSpec("reason", "核对意见")])
        if values is not None:
            self.app.run(
                lambda: self.app.services.cancellations.decide(
                    token, identifier, approve, values["reason"]
                ),
                lambda _: self.refresh_cancel(),
            )

    def set_ratio(self):
        """Set ratio."""
        identifier, token = self.selected(self.batches)["id"], self.app.token
        values = ask_form(
            self.app.root,
            "调整已检票退款比例",
            [FieldSpec("ratio", "退款比例0～100", "100"), FieldSpec("reason", "具体调整原因")],
        )
        if values:
            ratio = Decimal(values["ratio"])
            self.app.run(
                lambda: self.app.services.cancellations.set_ratio(
                    token, identifier, ratio, values["reason"]
                ),
                lambda _: self.refresh_cancel(),
            )

    def start_batch(self):
        """Start batch."""
        identifier, token = self.selected(self.batches)["id"], self.app.token
        self.app.run(
            lambda: self.app.services.cancellations.start_batch(token, identifier),
            lambda _: self.refresh_cancel(),
        )

    def absent(self):
        """Absent."""
        identifier, token = self.app.editor.selected_session()["id"], self.app.token
        self.app.run(
            lambda: self.app.services.checkins.mark_absent(token, identifier),
            lambda count: self.app.status.set(f"已标记{count}张未检票票据为缺席。"),
        )

    def refresh_refunds(self):
        """Refresh refunds."""
        token = self.app.token
        self.app.run(lambda: self.app.services.refunds.list(token), self.refunds.load)

    def refund(self, success):
        """Refund."""
        identifier, token = self.selected(self.refunds)["id"], self.app.token
        self.app.run(
            lambda: self.app.services.refunds.simulate(token, identifier, success=success),
            lambda _: self.refresh_refunds(),
        )

    def clear(self):
        """Clear."""
        self.clear_proposal()
        for table in (self.changes, self.cancellations, self.batches, self.refunds):
            table.load([])
