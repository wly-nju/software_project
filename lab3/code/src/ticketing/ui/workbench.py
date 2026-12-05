"""Desktop composition, asynchronous use cases and live-only scheduled publication."""

from decimal import InvalidOperation
from pathlib import Path
from queue import Empty, Queue
import threading
import tkinter as tk
from tkinter import ttk

from ticketing.application.catalog import CatalogService
from ticketing.application.payments import PaymentService
from ticketing.application.context import AccessDenied, ApplicationError, LoginSession
from ticketing.application.runtime import Services
from ticketing.application.execution import execute_task
from ticketing.infrastructure.config import ConfigurationError
from ticketing.domain.access import Role
from ticketing.domain.common import DomainError, utc_now
from ticketing.ui.admin import AdminPage
from ticketing.ui.pages import AuthPage, EditorPage, PublicPage
from ticketing.ui.orders import OrdersPage, ShopPage
from ticketing.ui.tickets import TicketsPage
from ticketing.ui.checker import CheckerPage
from ticketing.ui.management import ManagementPage
from ticketing.ui.reporting import ReportingPage


class AsyncRunner:
    """Use a result queue; callbacks and widget updates run only in Tk's main thread."""

    def __init__(self, app) -> None:
        """Init."""
        self.app = app
        self.queue: Queue = Queue()
        self.busy = False
        self.generation = 0
        app.root.after(80, self.poll)

    def submit(self, operation, success) -> None:
        """Prevent duplicate button submission and discard replies from an old login."""
        if self.busy:
            self.app.status.set("正在处理上一项操作，请稍候。")
            return
        self.busy = True
        self.app.status.set("正在处理……")
        self.app.set_busy(True)
        threading.Thread(
            target=self.worker, args=(self.generation, operation, success), daemon=True
        ).start()

    def worker(self, generation: int, operation, success) -> None:
        """Never access StringVar, Treeview, dialogs or any other Tk object here."""
        try:
            value, error = (
                execute_task(
                    operation, lambda: self.queue.put(("accepted", generation, None, None, None))
                ),
                None,
            )
        except (ApplicationError, DomainError, ConfigurationError) as exc:
            value, error = None, str(exc)
        except OSError:
            value, error = None, "本地文件读写失败，请检查文件是否存在、是否被占用以及文件夹权限。"
        # A worker boundary must reset the UI even for unexpected failures.
        except Exception as exc:  # pylint: disable=broad-exception-caught
            print(f"UI_TASK_FAILED:{type(exc).__name__}")
            value, error = None, "操作失败，请检查本地配置与数据库连接。"
        self.queue.put(("finished", generation, success, value, error))

    def poll(self) -> None:
        """Apply one result, then let success callbacks schedule the next operation."""
        try:
            phase, generation, callback, value, error = self.queue.get_nowait()
        except Empty:
            pass
        else:
            if phase == "accepted" and generation == self.generation:
                self.app.status.set("后台已接收此项操作，正在校验和处理；这还不是最终成功结果。")
            elif phase == "finished":
                self.busy = False
                self.app.set_busy(False)
            if phase == "finished" and generation == self.generation:
                if error:
                    self.app.status.set(error)
                else:
                    self.app.status.set("操作完成。")
                    callback(value)
        self.app.root.after(80, self.poll)


class Publisher:
    """Only periods while this scheduler is alive are eligible for automatic publication."""

    def __init__(
        self,
        catalog: CatalogService,
        notices: Queue,
        payments: PaymentService | None = None,
        maintenance=None,
    ) -> None:
        """Init."""
        self.catalog = catalog
        self.payments = payments
        self.maintenance = maintenance
        self.notices = notices
        self.stopped = threading.Event()
        self.since = utc_now()
        threading.Thread(target=self.work, daemon=True).start()

    def stop(self) -> None:
        """Signal shutdown without waiting for network timeouts on the UI thread."""
        self.stopped.set()

    def work(self) -> None:
        """Each successful scan advances the interval; errors keep it retryable."""
        warned = False
        while not self.stopped.wait(1):
            until = utc_now()
            try:
                count = self.catalog.publish_due(self.since, until)
                if self.maintenance:
                    results = self.maintenance()
                    expired = results.get("expired_orders", 0)
                    if "retry" in results.values():
                        raise ApplicationError("部分后台任务等待恢复后重试。")
                    if results.get("offline_uploads", 0):
                        self.notices.put("离线待同步记录已自动上传，异常记录请在管理员复核中查看。")
                else:
                    expired = self.payments.expire_due() if self.payments else 0
            except (ApplicationError, DomainError):
                if not warned:
                    self.notices.put(
                        "部分后台任务暂时失败，连接恢复后继续处理支付、候补、转赠、缺席和通知。"
                    )
                    warned = True
            else:
                self.since = until
                warned = False
                if count:
                    self.notices.put(f"有{count}个活动按计划发布，请刷新活动列表。")
                if expired:
                    self.notices.put(f"有{expired}个订单完成超时处理，请刷新我的订单。")


class Workbench:  # pylint: disable=too-many-instance-attributes
    """Compose pages; business authority and transactions remain in application services."""

    def __init__(self, root: tk.Tk, config_path: Path) -> None:
        """Init."""
        self.root, self.config_path = root, config_path
        self._services: Services | None = None
        self.session: LoginSession | None = None
        self.publisher: Publisher | None = None
        self.notices: Queue = Queue()
        self.buttons = []
        self.status = tk.StringVar(value="正在准备连接……")
        self.identity = tk.StringVar(value="未登录，可浏览公开活动")
        header = ttk.Frame(root, padding=(18, 12))
        header.pack(fill="x")
        ttk.Label(header, text="票遇", font=("Microsoft YaHei", 22, "bold")).pack(side="left")
        ttk.Label(header, textvariable=self.identity).pack(side="left", padx=24)
        self.button(header, "退出登录", self.logout)
        self.button(header, "重新连接", self.connect)
        self.button(header, "刷新当前权限", self.refresh_identity)
        self.tabs = ttk.Notebook(root)
        self.tabs.pack(fill="both", expand=True, padx=14, pady=(0, 8))
        self.public = PublicPage(self, self.tabs)
        self.auth_page = AuthPage(self, self.tabs)
        self.editor = EditorPage(self, self.tabs)
        self.admin = AdminPage(self, self.tabs)
        self.shop = ShopPage(self, self.tabs)
        self.orders = OrdersPage(self, self.tabs)
        self.tickets_page = TicketsPage(self, self.tabs)
        self.checker = CheckerPage(self, self.tabs)
        self.management = ManagementPage(self, self.tabs)
        self.reporting = ReportingPage(self, self.tabs)
        for page, label in (
            (self.public, "活动浏览"),
            (self.auth_page, "登录与注册"),
            (self.editor, "活动管理"),
            (self.admin, "授权与日志"),
            (self.shop, "观演人与下单"),
            (self.orders, "我的订单与消息"),
            (self.tickets_page, "票据与候补"),
            (self.checker, "在线与离线检票"),
            (self.management, "变更与取消"),
            (self.reporting, "名单统计与复核"),
        ):
            self.tabs.add(page.frame, text=label)
        self.tabs.hide(self.editor.frame)
        self.tabs.hide(self.admin.frame)
        self.tabs.hide(self.shop.frame)
        self.tabs.hide(self.orders.frame)
        for page in (self.tickets_page, self.checker, self.management, self.reporting):
            self.tabs.hide(page.frame)
        ttk.Label(root, textvariable=self.status, padding=(18, 10), wraplength=1050).pack(fill="x")
        self.runner = AsyncRunner(self)
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.after(250, self.poll_notices)

    @property
    def services(self) -> Services:
        """A disconnected page cannot accidentally operate on a half-loaded service."""
        if self._services is None:
            raise ApplicationError("尚未连接数据库，请先完成连接。")
        return self._services

    @property
    def token(self) -> str:
        """No page accepts an arbitrary user ID as its authenticated actor."""
        if self.session is None:
            raise AccessDenied("请先登录。")
        return self.session.token

    def button(self, parent, text: str, command) -> None:
        """Keep local parsing failures in the status bar, outside worker threads."""

        def invoke() -> None:
            """Invoke."""
            try:
                command()
            except (ApplicationError, DomainError, ValueError, InvalidOperation) as exc:
                self.status.set(
                    str(exc)
                    if isinstance(exc, (ApplicationError, DomainError))
                    else "格式不正确，请检查整数、金额和北京时间输入。"
                )

        widget = ttk.Button(parent, text=text, command=invoke)
        widget.pack(side="left", padx=(0, 8), pady=3)
        self.buttons.append(widget)

    def set_busy(self, busy: bool) -> None:
        """Page visibility is cosmetic; all authorization is also checked in services."""
        for button in self.buttons:
            button.state(["disabled" if busy else "!disabled"])

    def run(self, operation, success) -> None:
        """Pages pass plain captured data to the asynchronous runner."""
        self.runner.submit(operation, success)

    def connect(self) -> None:
        """Reconnecting creates a new process-local login registry."""
        self.run(lambda: Services.load(self.config_path), self.connected)

    def connected(self, services: Services) -> None:
        """Dispose previous resources only after a replacement loaded successfully."""
        if self.publisher:
            self.publisher.stop()
        if self._services:
            if self.session:
                self._services.device.clear(str(self.session.user.id))
            self._services.engine.dispose()
        self._services = services
        self.publisher = Publisher(
            services.catalog, self.notices, services.payments, services.maintain
        )
        self.activate(None)

    def activate(self, session: LoginSession | None) -> None:
        """Clear private data before switching identities or making another request."""
        if self.session and self._services:
            self._services.device.clear(str(self.session.user.id))
            if session is None or session.token != self.session.token:
                self._services.auth.registry.revoke(self.session.token)
        for child in self.root.winfo_children():
            if isinstance(child, tk.Toplevel):
                child.destroy()
        self.session = session
        self.runner.generation += 1
        self.editor.clear()
        self.admin.clear()
        self.shop.clear()
        self.orders.clear()
        for page in (self.tickets_page, self.checker, self.management, self.reporting):
            page.clear()
        if session:
            admin = session.user.can_access(Role.ADMINISTRATOR)
            self.editor.show_admin(admin)
            self.identity.set(session.user.username + (" · 平台管理员" if admin else " · 普通账号"))
            self.tabs.add(self.editor.frame, text="活动管理")
            self.tabs.add(self.orders.frame, text="我的订单与消息")
            managed = admin or any(grant.role == Role.ORGANIZER for grant in session.user.grants)
            checker = admin or any(grant.role == Role.CHECKER for grant in session.user.grants)
            for page, label, visible in (
                (self.tickets_page, "票据与候补", not admin),
                (self.checker, "在线与离线检票", checker),
                (self.management, "变更与取消", managed),
                (self.reporting, "名单统计与复核", managed),
            ):
                if visible:
                    self.tabs.add(page.frame, text=label)
                else:
                    self.tabs.hide(page.frame)
            if admin:
                self.tabs.add(self.admin.frame, text="授权与日志")
                self.tabs.hide(self.shop.frame)
            else:
                self.tabs.hide(self.admin.frame)
                self.tabs.add(self.shop.frame, text="观演人与下单")
            self.tabs.select(self.editor.frame)
            self.editor.refresh()
        else:
            self.identity.set("未登录，可浏览公开活动")
            self.tabs.hide(self.editor.frame)
            self.tabs.hide(self.admin.frame)
            self.tabs.hide(self.shop.frame)
            self.tabs.hide(self.orders.frame)
            for page in (self.tickets_page, self.checker, self.management, self.reporting):
                self.tabs.hide(page.frame)
            self.tabs.select(self.public.frame)
            self.public.refresh()

    def logout(self) -> None:
        """A successful logout invalidates the opaque token, not just the displayed label."""
        token = self.token
        self.run(lambda: self.services.auth.logout(token), lambda _: self.activate(None))

    def refresh_identity(self) -> None:
        """Role visibility can be refreshed while service-side authority is always current."""
        token = self.token
        self.run(lambda: self.services.auth.current(token), self.activate)

    def poll_notices(self) -> None:
        """Scheduled work communicates only strings; it does not touch Tk widgets."""
        if not self.runner.busy:
            try:
                self.status.set(self.notices.get_nowait())
            except Empty:
                pass
        self.root.after(250, self.poll_notices)

    def close(self) -> None:
        """Stop scheduling and discard outstanding callbacks without freezing the UI."""
        self.runner.generation += 1
        if self.publisher:
            self.publisher.stop()
        if self._services:
            if self.session:
                self._services.device.clear(str(self.session.user.id))
                self._services.auth.registry.revoke(self.session.token)
            self._services.engine.dispose()
        for task_id in self.root.tk.call("after", "info"):
            self.root.after_cancel(task_id)
        self.root.destroy()
