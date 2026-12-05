"""Tk desktop entry point; smoke mode builds pages without connecting to MySQL."""

from pathlib import Path
import tkinter as tk

from ticketing.ui.workbench import Workbench


def launch_desktop(config_path: Path, *, smoke_test: bool = False) -> None:
    """Launch the account/catalog workbench, or initialize widgets invisibly."""
    root = tk.Tk()
    if smoke_test:
        root.withdraw()
    root.title("票遇 · 活动票务与报名系统")
    width = min(1180, root.winfo_screenwidth() - 80)
    height = min(860, root.winfo_screenheight() - 120)
    root.geometry(f"{width}x{height}")
    root.minsize(min(1000, width), min(700, height))
    app = Workbench(root, config_path)
    if smoke_test:
        root.update_idletasks()
        app.close()
        print("GUI_SMOKE_OK: 十个业务页面及角色权限入口初始化成功。")
        return
    app.connect()
    root.mainloop()
