"""Administrative account/grant and audit views; authority is checked by services."""

from tkinter import ttk

from ticketing.application.catalog import ScopedGrant
from ticketing.application.context import ApplicationError
from ticketing.domain.access import AccountKind, Role
from ticketing.ui.widgets import FieldSpec, Form, RowTable, ask_form


class AdminPage:
    """Account directory excludes hashes; audit history has no modification buttons."""

    def __init__(self, app, parent) -> None:
        """Init."""
        self.app = app
        self.frame = ttk.Frame(parent, padding=16)
        self.users: dict[str, str] = {}
        controls = ttk.Frame(self.frame)
        controls.pack(fill="x", pady=8)
        app.button(controls, "刷新账号目录", self.refresh_users)
        app.button(controls, "创建独立管理员账号", self.create_admin)
        self.form = Form(
            self.frame,
            [
                FieldSpec("username", "目标普通账号"),
                FieldSpec("role", "授权角色", "组织者", ("组织者", "检票人员")),
            ],
        )
        self.form.frame.pack(fill="x")
        ttk.Label(
            self.frame,
            text="账号目录刷新后可在下方查看用户名。组织者授权使用当前载入活动；\n"
            "检票授权还需在活动管理页选中场次。授权后仍按活动/场次分别校验。",
        ).pack(anchor="w")
        grant_buttons = ttk.Frame(self.frame)
        grant_buttons.pack(fill="x", pady=8)
        app.button(grant_buttons, "授予指定范围权限", lambda: self.set_grant(True))
        app.button(grant_buttons, "撤销指定范围权限", lambda: self.set_grant(False))
        self.directory = RowTable(
            self.frame, [("username", "账号", 240), ("account_kind", "账号类别", 160)], height=4
        )
        self.directory.frame.pack(fill="x", pady=8)
        self.filters = Form(self.frame, [FieldSpec("action", "日志操作关键词（可留空）")])
        self.filters.frame.pack(fill="x")
        audit_buttons = ttk.Frame(self.frame)
        audit_buttons.pack(fill="x", pady=8)
        app.button(audit_buttons, "查询最近200条日志", self.refresh_logs)
        self.logs = RowTable(
            self.frame,
            [
                ("created_at", "时间（北京时间）", 160),
                ("actor_name", "账号（空为系统）", 160),
                ("action", "操作", 240),
                ("result", "结果", 80),
                ("reason", "原因", 260),
            ],
            height=5,
        )
        self.logs.frame.pack(fill="both", expand=True)

    def refresh_users(self) -> None:
        """Directory data cannot be used as a login token."""
        token = self.app.token
        self.app.run(lambda: self.app.services.auth.list_users(token), self.loaded_users)

    def loaded_users(self, rows: list[dict]) -> None:
        """Only ordinary accounts are valid targets for ordinary scoped roles."""
        self.users = {
            row["username"]: row["id"]
            for row in rows
            if row["account_kind"] == AccountKind.ORDINARY
        }
        self.directory.load(rows)

    def set_grant(self, enabled: bool) -> None:
        """The currently loaded event/session is explicit to the operator."""
        values = self.form.values()
        if values["username"] not in self.users:
            raise ApplicationError("请先刷新目录，并填写目录中的普通账号。")
        role = Role.ORGANIZER if values["role"] == "组织者" else Role.CHECKER
        scope = (
            self.app.editor.ref().id
            if role == Role.ORGANIZER
            else self.app.editor.selected_session()["id"]
        )
        grant = ScopedGrant(self.users[values["username"]], role, scope)
        token = self.app.token
        self.app.run(
            lambda: self.app.services.catalog.set_role(token, grant, enabled=enabled),
            lambda _: self.app.status.set("指定范围的授权已更新。"),
        )

    def create_admin(self) -> None:
        """Separate accounts prevent mixing ordinary activity ownership with admin identity."""
        values = ask_form(
            self.app.root,
            "创建管理员账号",
            [
                FieldSpec("username", "新管理员账号"),
                FieldSpec("password", "密码", secret=True),
                FieldSpec("confirmation", "确认密码", secret=True),
            ],
        )
        if values:
            if values.pop("confirmation") != values["password"]:
                raise ApplicationError("两次密码不一致。")
            token = self.app.token
            self.app.run(
                lambda: self.app.services.auth.create_admin(token, **values),
                lambda _: self.app.status.set("管理员账号已创建，可刷新目录查看。"),
            )

    def refresh_logs(self) -> None:
        """No service method accepts editing or deleting an audit record."""
        action = self.filters.values()["action"]
        token = self.app.token
        self.app.run(
            lambda: self.app.services.catalog.audit_logs(token, action=action), self.logs.load
        )

    def clear(self) -> None:
        """Do not retain a previous administrator's directory in another session."""
        self.users = {}
        self.directory.load([])
        self.logs.load([])
        self.form.load({"username": ""})
