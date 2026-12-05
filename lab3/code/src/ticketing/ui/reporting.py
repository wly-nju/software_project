"""Roster filters, role-aware export, statistics, correction review and audit archives."""

from pathlib import Path
from tkinter import filedialog, ttk

from ticketing.application.context import ApplicationError
from ticketing.domain.orders import TicketState
from ticketing.ui.widgets import (
    FieldSpec,
    Form,
    RowTable,
    ScrollArea,
    ask_form,
    parse_time,
    show_text,
    STATUS_NAMES,
)


class ReportingPage:
    """Large rosters scroll horizontally and vertically; export includes the full filtered result."""

    def __init__(self, app, parent):
        """Init."""
        self.app, self.scope = app, {}
        self.scroll = ScrollArea(parent)
        self.frame, body = self.scroll.frame, self.scroll.body
        self.states = {
            "全部": "",
            **{STATUS_NAMES.get(state.value, state.value): state.value for state in TicketState},
        }
        ttk.Label(
            body, text="在“活动管理”选择活动、场次和票种后，可套用筛选；留空查询当前全部授权范围。"
        ).pack(anchor="w")
        self.scope_label = ttk.Label(body, text="全部授权范围")
        self.scope_label.pack(anchor="w", pady=5)
        toolbar = ttk.Frame(body)
        toolbar.pack(fill="x")
        app.button(toolbar, "套用当前活动", lambda: self.capture_scope("event"))
        app.button(toolbar, "套用当前场次", lambda: self.capture_scope("session"))
        app.button(toolbar, "套用当前票种", lambda: self.capture_scope("type"))
        app.button(toolbar, "清除归属筛选", self.clear_scope)
        self.form = Form(
            body,
            [
                FieldSpec("state", "报名 / 检票状态", "全部", tuple(self.states)),
                FieldSpec("from", "报名起始（北京时间，可留空）"),
                FieldSpec("to", "报名截止（北京时间，可留空）"),
                FieldSpec("sensitive", "敏感资料", "脱敏", ("脱敏", "管理员完整资料")),
                FieldSpec("purpose", "完整资料处理用途（须填写）"),
            ],
        )
        self.form.frame.pack(fill="x")
        toolbar = ttk.Frame(body)
        toolbar.pack(fill="x", pady=6)
        app.button(toolbar, "查询名单", self.roster)
        app.button(toolbar, "导出完整筛选结果CSV", self.export)
        app.button(toolbar, "统计活动、场次及票种", self.statistics)
        app.button(toolbar, "申请误检票 / 误缺席更正", self.request_correction)
        self.roster_table = RowTable(
            body,
            [
                ("event", "活动", 180),
                ("spectator", "观演人", 120),
                ("buyer", "购票账号", 140),
                ("ticket_type", "票种", 130),
                ("state", "状态", 110),
                ("phone", "联系方式", 150),
                ("document", "证件", 180),
                ("price", "成交价", 90),
                ("starts_at", "开演时间", 170),
                ("paid_at", "支付时间", 170),
                ("checked_at", "历史检票时间", 170),
            ],
            5,
        )
        self.roster_table.frame.pack(fill="x", pady=6)
        self.stats = RowTable(
            body,
            [
                ("ticket_type", "票种 / 汇总", 180),
                ("capacity", "容量", 80),
                ("registered", "有效报名", 90),
                ("pending", "待支付", 80),
                ("refunding", "退票中", 80),
                ("unallocated", "未分配", 80),
                ("sellable", "当前可售", 90),
                ("waitlist", "候补", 70),
                ("checked", "当前检票", 90),
                ("absent", "当前缺席", 90),
                ("historically_checked", "历史检票", 90),
                ("reminder_subscriptions", "预约提醒", 90),
            ],
            4,
        )
        self.stats.frame.pack(fill="x", pady=6)
        toolbar = ttk.Frame(body)
        toolbar.pack(fill="x")
        for label, command in (
            ("刷新更正 / 离线复核", self.reviews),
            ("批准选中更正", lambda: self.decide(True)),
            ("驳回选中更正", lambda: self.decide(False)),
            ("记录离线异常复核结论", self.review_offline),
        ):
            app.button(toolbar, label, command)
        self.corrections = RowTable(
            body,
            [
                ("reason", "更正原因", 500),
                ("from_state", "原状态", 130),
                ("state", "处理状态", 130),
                ("review_reason", "审批意见", 350),
            ],
            3,
        )
        self.corrections.frame.pack(fill="x", pady=6)
        self.offline = RowTable(
            body,
            [
                ("state", "离线同步状态", 130),
                ("reason", "异常原因", 500),
                ("review_reason", "复核结论", 350),
                ("occurred_at", "实际发生时间", 180),
            ],
            3,
        )
        self.offline.frame.pack(fill="x", pady=6)
        self.audit_form = Form(
            body,
            [
                FieldSpec("actor_user_id", "日志操作者账号标识（可留空）"),
                FieldSpec("action", "动作关键词"),
                FieldSpec("object_type", "对象类型"),
                FieldSpec("object_id", "业务对象标识"),
                FieldSpec("from", "日志起始（北京时间）"),
                FieldSpec("to", "日志截止（北京时间）"),
            ],
        )
        self.audit_form.frame.pack(fill="x")
        toolbar = ttk.Frame(body)
        toolbar.pack(fill="x", pady=5)
        app.button(toolbar, "管理员查询日志", self.logs)
        app.button(toolbar, "查看选中日志详情", self.log_detail)
        app.button(toolbar, "归档筛选日志JSON", self.archive)
        self.audit = RowTable(
            body,
            [
                ("created_at", "记录时间", 170),
                ("actor_role", "操作者角色", 140),
                ("action", "动作", 260),
                ("object_type", "对象类型", 130),
                ("result", "结果", 100),
                ("reason", "原因", 330),
            ],
            4,
        )
        self.audit.frame.pack(fill="x", pady=6)

    def capture_scope(self, level):
        """Capture scope."""
        data = self.app.editor.data
        self.app.editor.ref()
        self.scope = {"event_id": data["id"]}
        label = data["name"]
        if level in {"session", "type"}:
            row = self.app.editor.selected_session()
            self.scope["session_id"] = row["id"]
            label += " / " + row["venue"]
        if level == "type":
            row = self.app.editor.types.selected()
            if not row:
                raise ApplicationError("请先选择票种。")
            self.scope["ticket_type_id"] = row["id"]
            label += " / " + row["name"]
        self.scope_label.configure(text=label)

    def clear_scope(self):
        """Clear scope."""
        self.scope = {}
        self.scope_label.configure(text="全部授权范围")

    def filters(self):
        """Filters."""
        values = self.form.values()
        result = {**self.scope, "state": self.states[values["state"]]}
        for key in ("from", "to"):
            if values[key].strip():
                result[key] = parse_time(values[key]).isoformat()
        return result, values["sensitive"] != "脱敏", values["purpose"]

    def roster(self):
        """Roster."""
        filters, sensitive, purpose = self.filters()
        token = self.app.token
        self.app.run(
            lambda: self.app.services.reports.roster(
                token, filters, include_sensitive=sensitive, purpose=purpose
            ),
            lambda rows: self.roster_table.load([{"id": row["ticket_id"], **row} for row in rows]),
        )

    def export(self):
        """Export."""
        filters, sensitive, purpose = self.filters()
        filename = filedialog.asksaveasfilename(
            parent=self.app.root,
            defaultextension=".csv",
            initialfile="报名名单.csv",
            filetypes=[("CSV名单", "*.csv")],
        )
        if filename:
            token = self.app.token

            def operation():
                """Operation."""
                content = self.app.services.reports.export(
                    token, filters, include_sensitive=sensitive, purpose=purpose
                )
                Path(filename).write_bytes(content)

            self.app.run(
                operation, lambda _: self.app.status.set("名单已导出，已按当前角色脱敏并记录审计。")
            )

    def statistics(self):
        """Statistics."""
        token, event_id = self.app.token, self.scope.get("event_id", "")
        self.app.run(lambda: self.app.services.reports.statistics(token, event_id), self.stats.load)

    def request_correction(self):
        """Request correction."""
        row = self.roster_table.selected()
        if not row:
            raise ApplicationError("请先选择名单中的误检票或误缺席记录。")
        values = ask_form(self.app.root, "误操作更正申请", [FieldSpec("reason", "误操作原因")])
        if values:
            token, identifier = self.app.token, row["ticket_id"]
            self.app.run(
                lambda: self.app.services.checkins.request_correction(
                    token, identifier, values["reason"]
                ),
                lambda _: self.reviews(),
            )

    def reviews(self):
        """Reviews."""
        token = self.app.token

        def loaded(data):
            """Loaded."""
            self.corrections.load(data["corrections"])
            self.offline.load(data["offline"])

        self.app.run(lambda: self.app.services.reports.reviews(token), loaded)

    def decide(self, approve):
        """Decide."""
        row = self.corrections.selected()
        if not row:
            raise ApplicationError("请选择更正申请。")
        values = ask_form(self.app.root, "更正审批", [FieldSpec("reason", "核对理由")])
        if values:
            token, identifier = self.app.token, row["id"]
            self.app.run(
                lambda: self.app.services.checkins.decide_correction(
                    token, identifier, approve, values["reason"]
                ),
                lambda _: self.reviews(),
            )

    def review_offline(self):
        """Review offline."""
        row = self.offline.selected()
        if not row:
            raise ApplicationError("请选择离线异常记录。")
        values = ask_form(
            self.app.root, "离线异常复核", [FieldSpec("reason", "实际核对结论，不恢复取消资格")]
        )
        if values:
            token, identifier = self.app.token, row["id"]
            self.app.run(
                lambda: self.app.services.checkins.review_offline(
                    token, identifier, values["reason"]
                ),
                lambda _: self.reviews(),
            )

    def audit_filters(self):
        """Audit filters."""
        result = self.audit_form.values()
        for key in ("from", "to"):
            if result[key].strip():
                result[key] = parse_time(result[key]).isoformat()
        return result

    def logs(self):
        """Logs."""
        token, filters = self.app.token, self.audit_filters()
        self.app.run(lambda: self.app.services.reports.logs(token, filters), self.audit.load)

    def log_detail(self):
        """Log detail."""
        row = self.audit.selected()
        if row:
            lines = [f"{key}：{value}" for key, value in row.items() if key != "before_after"]
            lines.extend(f"{key}：{value}" for key, value in row["before_after"].items())
            show_text(self.app.root, "审计日志详情", "\n".join(lines))

    def archive(self):
        """Archive."""
        filename = filedialog.asksaveasfilename(
            parent=self.app.root,
            defaultextension=".json",
            initialfile="日志归档.json",
            filetypes=[("JSON归档", "*.json")],
        )
        if filename:
            token, filters = self.app.token, self.audit_filters()
            self.app.run(
                lambda: Path(filename).write_bytes(
                    self.app.services.reports.archive_logs(token, filters)
                ),
                lambda _: self.app.status.set("日志已归档，数据库原始日志继续保留可查。"),
            )

    def clear(self):
        """Clear."""
        self.clear_scope()
        for table in (self.roster_table, self.stats, self.corrections, self.offline, self.audit):
            table.load([])
        for form in (self.form, self.audit_form):
            for key, variable in form.variables.items():
                variable.set("全部" if key == "state" else "脱敏" if key == "sensitive" else "")
