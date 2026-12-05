"""Desktop pages for public browsing, authentication and activity management."""

from datetime import timedelta
from io import BytesIO
from decimal import Decimal
import tkinter as tk
from tkinter import ttk
from PIL import Image, ImageTk

from ticketing.application.catalog import EventDraft, EventRef, SessionDraft, TicketTypeDraft
from ticketing.application.context import ApplicationError
from ticketing.domain.access import Role
from ticketing.domain.catalog import EventStatus
from ticketing.domain.common import utc_now
from ticketing.ui.widgets import (
    FieldSpec,
    Form,
    RowTable,
    ScrollArea,
    ask_form,
    display_time,
    parse_time,
    show_text,
    STATUS_NAMES,
)


class PublicPage:
    """Browse only committed published data, including a fresh check on detail lookup."""

    def __init__(self, app, parent) -> None:
        """Init."""
        self.app = app
        self.scroll = ScrollArea(parent)
        self.frame, body = self.scroll.frame, self.scroll.body
        self.filters = Form(
            body,
            [
                FieldSpec("keyword", "活动关键词"),
                FieldSpec("category", "分类（留空为全部）"),
                FieldSpec("city", "城市（留空为全部）"),
                FieldSpec("venue", "场馆（留空为全部）"),
                FieldSpec("date_from", "最早演出日期YYYY-MM-DD"),
                FieldSpec("date_to", "最晚演出日期YYYY-MM-DD"),
                FieldSpec("min_price", "最低票价"),
                FieldSpec("max_price", "最高票价"),
                FieldSpec("charge", "免费 / 收费", "全部", ("全部", "免费", "收费")),
                FieldSpec(
                    "status",
                    "活动状态",
                    "",
                    (
                        "",
                        "预约中",
                        "售票中",
                        "即将开演",
                        "已结束",
                        "已取消",
                        "暂停",
                        "满额",
                        "有余量",
                    ),
                ),
                FieldSpec("sort", "排序", "开售时间", ("开售时间", "热度", "价格", "演出时间")),
            ],
        )
        self.filters.frame.pack(fill="x")
        buttons = ttk.Frame(body)
        buttons.pack(fill="x", pady=10)
        app.button(buttons, "查询 / 刷新", self.refresh)
        app.button(buttons, "查看活动详情", self.detail)
        app.button(buttons, "查看宣传图片", self.images)
        app.button(buttons, "前往报名", self.purchase)
        app.button(buttons, "订阅开售提醒", lambda: self.subscribe(True))
        app.button(buttons, "取消提醒订阅", lambda: self.subscribe(False))
        self.table = RowTable(
            body,
            [
                ("name", "活动名称", 240),
                ("category", "分类", 110),
                ("city", "城市", 120),
                ("display_status", "状态", 110),
                ("min_price", "最低价", 90),
                ("max_price", "最高价", 90),
                ("available", "当前可售", 90),
                ("sold_out", "满额", 70),
            ],
            6,
        )
        self.table.frame.pack(fill="both", expand=True)
        ttk.Label(
            body, text="公开查询无需登录；报名与提醒需普通账号登录。取消活动保留展示并排在末尾。"
        ).pack(anchor="w", pady=8)

    def refresh(self) -> None:
        """Capture form values before dispatching network work."""
        values = self.filters.values()
        self.app.run(lambda: self.app.services.search.query(values), self.table.load)

    def detail(self) -> None:
        """A row UUID is never used as authority to reveal private drafts."""
        row = self.table.selected()
        if row:
            self.app.run(
                lambda: self.app.services.catalog.public_detail(row["id"]), self.show_detail
            )

    def show_detail(self, data: dict) -> None:
        """Render user-facing fields rather than raw JSON or SQL records."""
        lines = [data["name"], "分类：" + data["category"], "", data["description"], ""]
        for key, label in (
            ("hosts", "主承办方"),
            ("artists", "艺人介绍"),
            ("traffic", "交通指引"),
            ("notice", "观演须知"),
        ):
            if data.get("metadata", {}).get(key):
                lines.append(label + "：" + data["metadata"][key])
        for session in data["sessions"]:
            lines.append(
                f"{display_time(session['starts_at'])}  "
                f"{session['city']} / {session['venue']} / {STATUS_NAMES.get(session['sales_status'], session['sales_status'])}"
            )
            for item in data["types"]:
                if item["session_id"] == session["id"]:
                    lines.append(f"  {item['name']}  ¥{item['price']:.2f}  容量{item['capacity']}")
        show_text(self.app.root, data["name"], "\n".join(lines))

    def images(self):
        """Fetch pictures on explicit request rather than loading every activity image in a list."""
        row = self.table.selected()
        if not row:
            raise ApplicationError("请先选择活动。")

        def loaded(rows):
            """Loaded."""
            if not rows:
                self.app.status.set("该活动尚未上传宣传图。")
            for item in rows:
                window = tk.Toplevel(self.app.root)
                window.title(item["label"])
                image = Image.open(BytesIO(item["content"]))
                image.thumbnail((780, 620))
                photo = ImageTk.PhotoImage(image)
                label = ttk.Label(window, image=photo)
                label.image = photo
                label.pack(padx=12, pady=12)

        self.app.run(lambda: self.app.services.catalog.public_images(row["id"]), loaded)

    def purchase(self):
        """Pass IDs internally so participants need not copy storage identifiers."""
        if self.app.session is None:
            raise ApplicationError("请先使用普通账号登录。")
        row = self.table.selected()
        if not row:
            raise ApplicationError("请先选择活动。")
        if self.app.session.user.can_access(Role.ADMINISTRATOR):
            raise ApplicationError("请使用普通账号报名。")
        self.app.shop.event_map = {row["name"]: row["id"]}
        self.app.shop.form.set_choices("event", (row["name"],))
        self.app.tabs.select(self.app.shop.frame)
        self.app.shop.load_sessions()

    def subscribe(self, active):
        """Reminders are distinct from reservations and waitlist entries."""
        token = self.app.token
        row = self.table.selected()
        if not row:
            raise ApplicationError("请先选择活动。")
        self.app.run(
            lambda: self.app.services.notifications.subscribe(token, row["id"], active),
            lambda _: self.app.status.set("开售提醒订阅已更新；不会占用名额或改变候补顺位。"),
        )


class AuthPage:
    """Public registration never asks for an account kind or an administrator flag."""

    def __init__(self, app, parent) -> None:
        """Init."""
        self.app = app
        self.frame = ttk.Frame(parent, padding=32)
        ttk.Label(self.frame, text="登录票遇", font=("Microsoft YaHei", 18)).pack(
            anchor="w", pady=12
        )
        self.form = Form(
            self.frame, [FieldSpec("username", "账号"), FieldSpec("password", "密码", secret=True)]
        )
        self.form.frame.pack(anchor="w")
        buttons = ttk.Frame(self.frame)
        buttons.pack(anchor="w", pady=16)
        app.button(buttons, "登录", self.login)
        app.button(buttons, "注册普通账号", self.register)
        app.button(buttons, "模拟微信登录", self.simulate)
        ttk.Label(
            self.frame,
            text="模拟微信会创建新的演示普通账号，不进入任何已有账号。\n"
            "初始管理员需先在本机终端通过init-admin命令配置。",
            wraplength=650,
        ).pack(anchor="w", pady=12)

    def login(self) -> None:
        """Do not retain the entered password in a widget after dispatch."""
        values = self.form.values()
        self.form.variables["password"].set("")
        self.app.run(lambda: self.app.services.auth.login(**values), self.app.activate)

    def register(self) -> None:
        """Registration and login remain distinct, visible outcomes."""
        values = self.form.values()
        self.form.variables["password"].set("")
        self.app.run(
            lambda: self.app.services.auth.register(**values),
            lambda _: self.app.status.set("注册成功，请输入密码后登录。"),
        )

    def simulate(self) -> None:
        """The button is explicitly an external-channel simulation."""
        self.app.run(self.app.services.auth.simulated_wechat_login, self.app.activate)


class EditorPage:  # pylint: disable=too-many-instance-attributes
    """Related view widgets share one loaded activity and its aggregate version."""

    def __init__(self, app, parent) -> None:
        """Init."""
        self.app = app
        self.frame = ttk.Frame(parent, padding=12)
        self.data: dict | None = None
        toolbar = ttk.Frame(self.frame)
        toolbar.pack(fill="x")
        app.button(toolbar, "刷新活动", self.refresh)
        app.button(toolbar, "申请新活动", self.request)
        app.button(toolbar, "载入选中活动", self.load_selected)
        self.events = RowTable(
            self.frame,
            [("name", "活动名称", 320), ("category", "分类", 120), ("status", "阶段", 180)],
            height=4,
        )
        self.events.frame.pack(fill="x", pady=8)
        self.heading = ttk.Label(self.frame, text="请先载入活动；申请创建不等于已获得组织者权限。")
        self.heading.pack(anchor="w", pady=5)
        tabs = ttk.Notebook(self.frame)
        tabs.pack(fill="both", expand=True)
        basics = ttk.Frame(tabs, padding=12)
        config = ttk.Frame(tabs, padding=12)
        regions = ttk.Frame(tabs, padding=12)
        tabs.add(basics, text="基本资料与审核")
        tabs.add(config, text="场次与票种")
        tabs.add(regions, text="区域与座位")
        self.form = Form(
            basics,
            [
                FieldSpec("name", "名称"),
                FieldSpec("category", "分类"),
                FieldSpec("description", "简介"),
                FieldSpec(
                    "publish_at",
                    "计划发布（北京时间）",
                    display_time(utc_now() + timedelta(days=1)),
                ),
            ],
        )
        self.form.frame.pack(fill="x")
        controls = ttk.Frame(basics)
        controls.pack(fill="x", pady=12)
        app.button(controls, "保存草稿 / 已发布简介", self.save)
        app.button(controls, "提交内容审核", self.submit)
        review = ttk.Frame(basics)
        self.review_controls = review
        review.pack(fill="x", pady=6)
        for label, action in (
            ("批准创建", "create_yes"),
            ("驳回创建", "create_no"),
            ("通过内容审核", "review_yes"),
            ("驳回内容审核", "review_no"),
            ("立即发布", "publish"),
            ("下架", "withdraw"),
        ):
            app.button(review, label, lambda command=action: self.admin_action(command))
        ttk.Label(
            basics,
            text="审批、发布和下架由管理员执行。核心配置仅在草稿或驳回阶段可编辑。\n"
            "过期发布计划需管理员明确点击“立即发布”；当前不自动补发离线错过的计划。",
            wraplength=850,
        ).pack(anchor="w", pady=10)
        self.feedback = ttk.Label(basics, text="", wraplength=850)
        self.feedback.pack(anchor="w")
        self._build_configuration(app, config, regions)

    def _build_configuration(self, app, config, regions) -> None:
        """Separate configuration widgets from the activity's basic/review fields."""
        self.sessions = RowTable(
            config,
            [
                ("starts_at", "开始（北京时间）", 170),
                ("city", "城市", 120),
                ("venue", "场地", 260),
                ("capacity", "容量", 80),
            ],
            height=4,
        )
        self.sessions.frame.pack(fill="x")
        self.sessions.tree.bind("<<TreeviewSelect>>", lambda _: self.filter_children())
        config_buttons = ttk.Frame(config)
        config_buttons.pack(fill="x", pady=8)
        app.button(config_buttons, "添加场次", self.add_session)
        app.button(config_buttons, "为选中场次添加票种", self.add_type)
        self.types = RowTable(
            config,
            [("name", "票种", 220), ("price", "价格", 150), ("capacity", "容量", 100)],
            height=4,
        )
        self.types.frame.pack(fill="both", expand=True)
        region_buttons = ttk.Frame(regions)
        region_buttons.pack(fill="x", pady=8)
        app.button(region_buttons, "为选中场次添加区域", self.add_zone)
        app.button(region_buttons, "为选中区域添加座位", self.add_seat)
        ttk.Label(regions, text="请先在“场次与票种”中选择场次，再选择区域。").pack(anchor="w")
        self.zones = RowTable(regions, [("name", "区域", 240), ("capacity", "容量", 100)], height=4)
        self.zones.frame.pack(fill="x", pady=8)
        self.seats = RowTable(regions, [("label", "座位名称", 240)], height=4)
        self.seats.frame.pack(fill="both", expand=True)

    def refresh(self) -> None:
        """The service decides which activities the current account can see."""
        token = self.app.token
        self.app.run(lambda: self.app.services.catalog.list_events(token), self.events.load)

    def clear(self) -> None:
        """Do not leave another user's activity details visible after logout."""
        self.data = None
        for table in (self.events, self.sessions, self.types, self.zones, self.seats):
            table.load([])
        self.form.load({"name": "", "category": "", "description": ""})
        self.heading.configure(text="请先载入活动。")
        self.feedback.configure(text="")

    def show_admin(self, enabled: bool) -> None:
        """Ordinary accounts do not see administrative decision buttons."""
        if enabled:
            self.review_controls.pack(fill="x", pady=6)
        else:
            self.review_controls.pack_forget()

    def ref(self) -> EventRef:
        """Use the loaded version, not a possibly changed list selection."""
        if self.data is None:
            raise ApplicationError("请先载入活动。")
        return EventRef(self.data["id"], self.data["version"])

    def selected_session(self) -> dict:
        """A session must come from the currently loaded activity's table."""
        row = self.sessions.selected()
        if not row:
            raise ApplicationError("请先在“场次与票种”中选择一个场次。")
        return row

    def load_selected(self) -> None:
        """Selecting another row alone never changes a pending edit's target."""
        row = self.events.selected()
        if row:
            self.load(row["id"])

    def load(self, event_id: str) -> None:
        """Refresh authority and aggregate version along with configuration."""
        token = self.app.token
        self.app.run(lambda: self.app.services.catalog.detail(token, event_id), self.loaded)

    def loaded(self, data: dict) -> None:
        """Only a verified service result becomes editable view state."""
        self.data = data
        self.heading.configure(
            text=f"当前载入：{data['name']}　"
            f"{'有管理权限' if data['can_manage'] else '申请人只读 / 等待授权'}"
        )
        self.form.load(
            {
                **data,
                "publish_at": display_time(data["publish_at"])
                or display_time(utc_now() + timedelta(days=1)),
            }
        )
        self.sessions.load(data["sessions"])
        self.feedback.configure(
            text="最近驳回意见：" + data["feedback"] if data["feedback"] else ""
        )
        self.filter_children()

    def filter_children(self) -> None:
        """Filter already-loaded data locally without touching the database."""
        row = self.sessions.selected()
        session_id = row["id"] if row else None
        for table, key in ((self.types, "types"), (self.zones, "zones"), (self.seats, "seats")):
            table.load(
                [
                    item
                    for item in (self.data or {}).get(key, [])
                    if item["session_id"] == session_id
                ]
            )

    def mutate(self, operation) -> None:
        """Capture the actor/ref on the main thread, refresh the same event on success."""
        token, ref = self.app.token, self.ref()
        self.app.run(
            lambda: operation(self.app.services.catalog, token, ref), lambda _: self.load(ref.id)
        )

    def request(self) -> None:
        """Creating a request cannot self-assign an organizer role."""
        values = ask_form(
            self.app.root,
            "申请创建活动",
            [
                FieldSpec("name", "活动名称"),
                FieldSpec("category", "分类"),
                FieldSpec("description", "简介"),
            ],
        )
        if values:
            token = self.app.token
            self.app.run(
                lambda: self.app.services.catalog.request_creation(token, EventDraft(**values)),
                self.load,
            )

    def save(self) -> None:
        """Published changes are limited to description, with clear feedback on other fields."""
        values = self.form.values()
        if self.data and self.data["status"] == EventStatus.PUBLISHED:
            if values["name"] != self.data["name"] or values["category"] != self.data["category"]:
                raise ApplicationError("已发布活动的名称和分类不能直接修改。")
            self.mutate(
                lambda service, token, ref: service.update_description(
                    token, ref, values["description"]
                )
            )
        else:
            draft = EventDraft(values["name"], values["category"], values["description"])
            self.mutate(lambda service, token, ref: service.edit_event(token, ref, draft))

    def submit(self) -> None:
        """Use an explicit Beijing-time input, converted before background submission."""
        publish_at = parse_time(self.form.values()["publish_at"])
        self.mutate(lambda service, token, ref: service.submit_review(token, ref, publish_at))

    def admin_action(self, command: str) -> None:
        """Visible buttons cannot replace service-side administrator checks."""
        reason = ""
        if command in {"create_no", "review_no", "withdraw"}:
            answer = ask_form(self.app.root, "填写原因", [FieldSpec("reason", "具体原因")])
            if answer is None:
                return
            reason = answer.get("reason", "")
        operations = {
            "create_yes": lambda service, token, ref: service.decide_creation(token, ref, True),
            "create_no": lambda service, token, ref: service.decide_creation(
                token, ref, False, reason
            ),
            "review_yes": lambda service, token, ref: service.review(token, ref, True),
            "review_no": lambda service, token, ref: service.review(token, ref, False, reason),
            "publish": lambda service, token, ref: service.publish(token, ref),
            "withdraw": lambda service, token, ref: service.withdraw(token, ref, reason),
        }
        self.mutate(operations[command])

    def add_session(self) -> None:
        """A dialog captures each session; multiple sessions are supported."""
        start = utc_now() + timedelta(days=8)
        values = ask_form(
            self.app.root,
            "添加场次（时间均为北京时间）",
            [
                FieldSpec("city", "城市"),
                FieldSpec("venue", "场地"),
                FieldSpec("starts_at", "演出开始", display_time(start)),
                FieldSpec("ends_at", "演出结束", display_time(start + timedelta(hours=2))),
                FieldSpec("sales_opens_at", "报名开始", display_time(start - timedelta(days=7))),
                FieldSpec("sales_closes_at", "报名截止", display_time(start - timedelta(days=1))),
                FieldSpec("capacity", "场次容量", "100"),
                FieldSpec("waitlist", "候补", "关闭", ("关闭", "开启")),
                FieldSpec("transfer", "转赠", "关闭", ("关闭", "开启")),
            ],
        )
        if values:
            draft = SessionDraft(
                values["city"],
                values["venue"],
                parse_time(values["starts_at"]),
                parse_time(values["ends_at"]),
                parse_time(values["sales_opens_at"]),
                parse_time(values["sales_closes_at"]),
                int(values["capacity"]),
                values["waitlist"] == "开启",
                values["transfer"] == "开启",
            )
            self.mutate(lambda service, token, ref: service.add_session(token, ref, draft))

    def add_type(self) -> None:
        """The region choice is resolved to an ID, not accepted as an unchecked label."""
        session = self.selected_session()
        zones = {
            row["name"]: row["id"]
            for row in (self.data or {}).get("zones", [])
            if row["session_id"] == session["id"]
        }
        values = ask_form(
            self.app.root,
            "添加票种 / 免费报名类别",
            [
                FieldSpec("name", "票种名称"),
                FieldSpec("capacity", "容量", "100"),
                FieldSpec("price", "价格，免费填0", "0"),
                FieldSpec("zone", "区域", "不指定区域", tuple(["不指定区域", *zones])),
                FieldSpec("seat_required", "是否必须选座", "否", ("否", "是")),
                FieldSpec("rules", "规则说明"),
            ],
        )
        if values:
            draft = TicketTypeDraft(
                values["name"],
                int(values["capacity"]),
                Decimal(values["price"]),
                (
                    {
                        "description": values["rules"],
                        "seat_required": values["seat_required"] == "是",
                    }
                    if values["rules"].strip()
                    else {}
                ),
                zones.get(values["zone"]),
            )
            self.mutate(
                lambda service, token, ref: service.add_ticket_type(
                    token, ref, session["id"], draft
                )
            )

    def add_zone(self) -> None:
        """Create a region within the selected session's capacity."""
        session = self.selected_session()
        values = ask_form(
            self.app.root,
            "添加区域",
            [
                FieldSpec("name", "区域名称"),
                FieldSpec("capacity", "区域容量", str(session["capacity"])),
            ],
        )
        if values:
            capacity = int(values["capacity"])
            self.mutate(
                lambda service, token, ref: service.add_zone(
                    token, ref, session["id"], values["name"], capacity
                )
            )

    def add_seat(self) -> None:
        """Seats are named within the selected region, and checked again by the service."""
        session, zone = self.selected_session(), self.zones.selected()
        if zone is None:
            raise ApplicationError("请先选择区域。")
        values = ask_form(self.app.root, "添加座位", [FieldSpec("label", "座位名称，如A01")])
        if values:
            self.mutate(
                lambda service, token, ref: service.add_seat(
                    token, ref, session["id"], zone["id"], values["label"]
                )
            )
