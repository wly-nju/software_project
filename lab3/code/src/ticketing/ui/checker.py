"""Online QR image checks and explicit offline-device download, scan and recovery upload."""

from pathlib import Path
from tkinter import filedialog, ttk

from ticketing.application.context import ApplicationError
from ticketing.infrastructure.qrcodes import decode_image
from ticketing.ui.widgets import FieldSpec, Form, RowTable, ScrollArea, display_time, show_text


class CheckerPage:
    """Local offline scanning keeps running without making a MySQL or HTTP request."""

    def __init__(self, app, parent):
        """Init."""
        self.app, self.session_map = app, {}
        self.scroll = ScrollArea(parent)
        self.frame, body = self.scroll.frame, self.scroll.body
        self.form = Form(
            body,
            [
                FieldSpec("session", "授权检票场次", choices=("",)),
                FieldSpec("credential", "扫描器输入 / 二维码内容", secret=True),
            ],
        )
        self.form.frame.pack(fill="x")
        toolbar = ttk.Frame(body)
        toolbar.pack(fill="x", pady=8)
        for label, command in (
            ("刷新授权场次", self.refresh),
            ("读取二维码图片", self.read_image),
            ("在线核验并检票", self.online),
            ("下载本场离线资料", self.download),
        ):
            app.button(toolbar, label, command)
        simulation = ttk.Frame(body)
        simulation.pack(fill="x", pady=5)
        app.button(simulation, "模拟断网：暂停后台上传", lambda: self.simulate_network(False))
        app.button(simulation, "模拟恢复联网：自动上传", lambda: self.simulate_network(True))
        ttk.Label(
            body,
            text="离线资料须事先联网下载，缓存加密保存。断网期间无法实时获知取消、转赠、凭证替换及撤权；\n"
            "不同设备可能重复放行，恢复联网后必须同步并复核异常。退出登录禁用缓存，未同步记录保留。",
            wraplength=1000,
        ).pack(anchor="w", pady=10)
        self.bundles = RowTable(
            body,
            [
                ("session_label", "已下载检票场次", 500),
                ("tickets", "缓存有效票数", 130),
                ("expires_at", "恢复同步期限", 250),
            ],
            5,
        )
        self.bundles.frame.pack(fill="x")
        toolbar = ttk.Frame(body)
        toolbar.pack(fill="x", pady=8)
        for label, command in (
            ("刷新本机离线资料", self.local_bundles),
            ("离线核验并缓存", self.offline),
            ("恢复联网：上传待同步记录", self.sync),
            ("清除可用离线资料", self.clear_cache),
        ):
            app.button(toolbar, label, command)
        self.result = ttk.Label(body, text="请选择场次并扫描。", wraplength=1000)
        self.result.pack(anchor="w", pady=20)

    def refresh(self):
        """Refresh."""
        token = self.app.token

        def loaded(rows):
            """Loaded."""
            self.session_map = {
                f"{display_time(row['starts_at'])} / {row['city']} / {row['venue']} · {index+1}": row[
                    "id"
                ]
                for index, row in enumerate(rows)
            }
            self.form.set_choices("session", tuple(self.session_map))

        self.app.run(lambda: self.app.services.checkins.sessions(token), loaded)

    def session_id(self):
        """Session id."""
        value = self.session_map.get(self.form.values()["session"])
        if not value:
            raise ApplicationError("请先刷新并选择授权检票场次。")
        return value

    def read_image(self):
        """Read image."""
        filename = filedialog.askopenfilename(
            parent=self.app.root, filetypes=[("二维码图片", "*.png *.jpg *.jpeg")]
        )
        if filename:
            self.app.run(
                lambda: decode_image(Path(filename).read_bytes()),
                self.form.variables["credential"].set,
            )

    def online(self):
        """Online."""
        token, session_id, raw = self.app.token, self.session_id(), self.form.values()["credential"]

        def loaded(result):
            """Loaded."""
            self.result.configure(
                text=("重复扫描，首次核销：" if result["duplicate"] else "检票成功：")
                + f"{result['name']} / {result['ticket_type']} / {result['seat']} / {display_time(result['checked_at'])}"
            )
            self.form.variables["credential"].set("")

        self.app.run(lambda: self.app.services.checkins.scan(token, session_id, raw), loaded)

    def download(self):
        """Download."""
        token, session_id, user_id = (
            self.app.token,
            self.session_id(),
            str(self.app.session.user.id),
        )

        def operation():
            """Operation."""
            encrypted = self.app.services.checkins.download(token, session_id)
            return self.app.services.device.store_bundle(user_id, encrypted)

        self.app.run(operation, lambda _: self.local_bundles())

    def local_bundles(self):
        """Local bundles."""
        user_id = str(self.app.session.user.id)
        self.app.run(lambda: self.app.services.device.bundles(user_id), self.bundles.load)

    def offline(self):
        """Offline."""
        row = self.bundles.selected()
        if not row:
            raise ApplicationError("请先选中本机已下载的离线场次资料。")
        user_id, bundle_id, raw = (
            str(self.app.session.user.id),
            row["id"],
            self.form.values()["credential"],
        )

        def loaded(result):
            """Loaded."""
            self.result.configure(text=result["result"] + " 姓名：" + result["name"])
            self.form.variables["credential"].set("")

        self.app.run(lambda: self.app.services.device.scan(user_id, bundle_id, raw), loaded)

    def sync(self):
        """Sync."""
        token, services = self.app.token, self.app.services

        def operation():
            """Operation."""
            services.device.sync_paused = False
            return services.sync_offline(token)

        def loaded(rows):
            """Loaded."""
            accepted = sum(row["state"] == "accepted" for row in rows)
            self.result.configure(
                text=f"同步完成：有效{accepted}条，异常或已复核{len(rows)-accepted}条。"
            )
            if rows:
                show_text(
                    self.app.root,
                    "离线同步结果",
                    "\n".join(f"{row['state']}：{row['reason'] or '核销已记录'}" for row in rows),
                )

        self.app.run(operation, loaded)

    def simulate_network(self, connected):
        """Demonstration mode pauses only uploads; actual offline scans never contact MySQL."""
        self.app.services.device.sync_paused = not connected
        self.result.configure(
            text=(
                "已恢复自动上传，后台下一轮会核对待同步记录。"
                if connected
                else "演示离线模式已开启，缓存记录不会后台上传；线上功能仍可使用。"
            )
        )

    def clear_cache(self):
        """Clear cache."""
        user_id = str(self.app.session.user.id)
        self.app.run(
            lambda: self.app.services.device.clear(user_id), lambda _: self.local_bundles()
        )

    def clear(self):
        """Clear."""
        self.session_map = {}
        self.form.set_choices("session", ())
        self.form.variables["credential"].set("")
        self.bundles.load([])
        self.result.configure(text="请选择场次并扫描。")
