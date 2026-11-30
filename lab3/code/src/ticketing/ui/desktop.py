"""Small desktop shell with a non-blocking database connection check."""

from pathlib import Path
from queue import Empty, Queue
import threading
import tkinter as tk
from tkinter import ttk

from ticketing.infrastructure.config import ConfigurationError, load_database_settings
from ticketing.infrastructure.database import DatabaseUnavailable, check_database


class SetupWindow:
    """Display setup status; business pages will be added in later batches."""

    def __init__(self, master: tk.Tk, config_path: Path) -> None:
        self.frame = ttk.Frame(master, padding=28)
        self.config_path = config_path
        self.results: Queue[str] = Queue()
        self.message = tk.StringVar(value="工程骨架已启动，尚未连接数据库。")
        self.frame.pack(fill="both", expand=True)
        ttk.Label(self.frame, text="票遇 · 活动票务与报名系统", font=("Microsoft YaHei", 18)).pack(
            anchor="w", pady=(0, 18)
        )
        ttk.Label(self.frame, text="实验三 / 第一步：工程环境验证").pack(anchor="w")
        ttk.Label(
            self.frame,
            text="已建立界面、应用服务、领域和数据访问层；报名购票等业务将分批实现。",
            wraplength=600,
        ).pack(anchor="w", pady=16)
        self.check_button = ttk.Button(self.frame, text="检查数据库连接", command=self.start_check)
        self.check_button.pack(anchor="w", pady=8)
        ttk.Label(self.frame, textvariable=self.message, wraplength=600).pack(
            anchor="w", pady=16
        )
        ttk.Label(
            self.frame, text="密码仅保存在本机config.local.toml，不会显示在检查结果中。"
        ).pack(anchor="w")
        self.frame.after(100, self.poll_results)

    def start_check(self) -> None:
        """Do network work outside Tk's UI thread."""
        self.check_button.state(["disabled"])
        self.message.set("正在检查数据库……")
        threading.Thread(target=self.database_worker, daemon=True).start()

    def database_worker(self) -> None:
        """Only put text into a queue; do not touch Tk widgets from this thread."""
        try:
            health = check_database(load_database_settings(self.config_path))
            message = f"连接成功：MySQL {health.server_version}，数据库{health.database_name}。"
        except (ConfigurationError, DatabaseUnavailable) as exc:
            message = str(exc)
        self.results.put(message)

    def poll_results(self) -> None:
        """Apply worker results in the UI thread."""
        try:
            self.message.set(self.results.get_nowait())
            self.check_button.state(["!disabled"])
        except Empty:
            pass
        self.frame.after(100, self.poll_results)


def launch_desktop(config_path: Path, *, smoke_test: bool = False) -> None:
    """Launch the desktop, or initialize it invisibly for an installation smoke check."""
    root = tk.Tk()
    if smoke_test:
        root.withdraw()
    root.title("票遇 · 实验三")
    root.geometry("760x420")
    root.minsize(680, 360)
    SetupWindow(root, config_path)
    if smoke_test:
        root.update_idletasks()
        root.destroy()
        print("GUI_SMOKE_OK: Tk窗口和基础控件初始化成功。")
        return
    root.mainloop()
