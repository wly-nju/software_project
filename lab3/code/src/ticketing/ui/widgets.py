"""Small reusable desktop forms and tables; all widget access stays on the Tk thread."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import tkinter as tk
from tkinter import ttk

DISPLAY_ZONE = timezone(timedelta(hours=8))
TIME_FORMAT = "%Y-%m-%d %H:%M"
STATUS_NAMES = {
    "draft": "草稿 / 创建授权",
    "reviewing": "待内容审核",
    "rejected": "审核驳回",
    "approved": "已通过待发布",
    "published": "已发布",
    "withdrawn": "已下架",
    "pending_payment": "待支付",
    "registered": "已报名",
    "cancelled": "已取消",
    "confirmed": "已确认 / 含有效票",
    "closed": "已关闭",
    "pending": "处理中",
    "succeeded": "成功",
    "failed": "失败",
    "late_success": "异常支付",
    "refunding": "退票中",
    "refunded": "已退票",
    "invalidated": "已失效（场次取消）",
    "checked_in": "已检票",
    "absent": "已缺席",
    "waiting": "候补排队中",
    "promoted": "已递补",
    "expired": "已过期",
    "superseded": "已取得同场票而结束",
    "accepted": "已确认",
    "anomaly": "待异常复核",
    "reviewed": "已复核",
    "abandoned": "已放弃",
}
STATUS_NAMES.update(
    {
        "normal": "普通退票",
        "cancellation": "场次取消退款",
        "participant": "参与者",
        "organizer": "组织者",
        "checker": "检票人员",
        "administrator": "平台管理员",
        "system": "系统",
        "ordinary": "普通账号",
        "scheduled": "待开售",
        "open": "可报名",
        "paused": "暂停售票",
        "ended": "已结束",
    }
)


def display_time(value: datetime | None) -> str:
    """The interface consistently uses Beijing time."""
    return value.astimezone(DISPLAY_ZONE).strftime(TIME_FORMAT) if value else ""


def parse_time(text: str) -> datetime:
    """A form's explicit Beijing-time label defines naive input interpretation."""
    return datetime.strptime(text.strip(), TIME_FORMAT).replace(tzinfo=DISPLAY_ZONE)


@dataclass(frozen=True)
class FieldSpec:
    """Optional choices are read-only; secrets use a masked entry."""

    key: str
    label: str
    default: str = ""
    choices: tuple[str, ...] = ()
    secret: bool = False


class Form:
    """A labeled entry collection suitable for dialogs and persistent panels."""

    def __init__(self, parent, specs: list[FieldSpec]) -> None:
        """Init."""
        self.frame = ttk.Frame(parent)
        self.variables: dict[str, tk.StringVar] = {}
        self.widgets = {}
        self.frame.columnconfigure(1, weight=1)
        for index, spec in enumerate(specs):
            variable = tk.StringVar(value=spec.default)
            self.variables[spec.key] = variable
            ttk.Label(self.frame, text=spec.label).grid(row=index, column=0, sticky="w", pady=5)
            if spec.choices:
                widget = ttk.Combobox(
                    self.frame,
                    textvariable=variable,
                    values=spec.choices,
                    state="readonly",
                    width=34,
                )
            else:
                widget = ttk.Entry(
                    self.frame, textvariable=variable, width=36, show="*" if spec.secret else ""
                )
            widget.grid(row=index, column=1, sticky="ew", padx=(12, 0), pady=5)
            self.widgets[spec.key] = widget

    def values(self) -> dict[str, str]:
        """Call only on the main thread, before starting a worker."""
        return {key: variable.get() for key, variable in self.variables.items()}

    def load(self, values: dict) -> None:
        """Update only known fields, so database metadata never becomes a form control."""
        for key, variable in self.variables.items():
            if key in values:
                variable.set(values[key])

    def set_choices(self, key: str, choices: tuple[str, ...]) -> None:
        """Refresh a read-only choice list without silently selecting a stale record ID."""
        self.widgets[key].configure(values=choices)
        if self.variables[key].get() not in choices:
            self.variables[key].set(choices[0] if choices else "")


# Composition-only widget: callers use frame/body rather than a behavior interface.
class ScrollArea:  # pylint: disable=too-few-public-methods
    """Keep long purchase panels reachable on smaller laptop displays."""

    def __init__(self, parent) -> None:
        """Init."""
        self.frame = ttk.Frame(parent)
        self.canvas = tk.Canvas(self.frame, highlightthickness=0)
        scrollbar = ttk.Scrollbar(self.frame, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)
        self.body = ttk.Frame(self.canvas, padding=12)
        window = self.canvas.create_window(0, 0, window=self.body, anchor="nw")
        self.body.bind(
            "<Configure>", lambda _: self.canvas.configure(scrollregion=self.canvas.bbox("all"))
        )
        self.canvas.bind(
            "<Configure>", lambda event: self.canvas.itemconfigure(window, width=event.width)
        )


class RowTable:
    """Hide UUIDs as row IDs, while keeping the user's selection mapped to its data."""

    def __init__(self, parent, columns: list[tuple[str, str, int]], height: int = 8) -> None:
        """Init."""
        self.frame = ttk.Frame(parent)
        self.status_names = STATUS_NAMES
        names = [item[0] for item in columns]
        self.tree = ttk.Treeview(
            self.frame, columns=names, show="headings", height=height, selectmode="browse"
        )
        for key, title, width in columns:
            self.tree.heading(key, text=title)
            self.tree.column(key, width=width, minwidth=60)
        scroll = ttk.Scrollbar(self.frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        horizontal = ttk.Scrollbar(self.frame, orient="horizontal", command=self.tree.xview)
        self.tree.configure(xscrollcommand=horizontal.set)
        self.frame.columnconfigure(0, weight=1)
        self.frame.rowconfigure(0, weight=1)
        self.tree.grid(row=0, column=0, sticky="nsew")
        scroll.grid(row=0, column=1, sticky="ns")
        horizontal.grid(row=1, column=0, sticky="ew")
        self.rows: dict[str, dict] = {}

    def load(self, rows: list[dict]) -> None:
        """Preserve a still-valid selection after a refresh."""
        selected = self.tree.selection()
        self.tree.delete(*self.tree.get_children())
        self.rows = {row["id"]: row for row in rows}
        columns = self.tree["columns"]
        for key, row in self.rows.items():
            self.tree.insert(
                "", "end", iid=key, values=[self._display(row.get(name, "")) for name in columns]
            )
        if selected and selected[0] in self.rows:
            self.tree.selection_set(selected[0])

    def _display(self, value) -> str:
        """Display."""
        if isinstance(value, bool):
            return "是" if value else "否"
        if isinstance(value, Decimal):
            return f"{value:.2f}"
        if isinstance(value, datetime):
            return display_time(value)
        return self.status_names.get(str(value), str(value)) if value is not None else ""

    def selected(self) -> dict | None:
        """Do not derive IDs from visible labels or a stale row number."""
        selection = self.tree.selection()
        return self.rows.get(selection[0]) if selection else None


def ask_form(parent, title: str, specs: list[FieldSpec]) -> dict[str, str] | None:
    """A modal input dialog collects data locally; network work happens after it closes."""
    dialog = tk.Toplevel(parent)
    dialog.title(title)
    dialog.transient(parent)
    dialog.resizable(False, False)
    form = Form(dialog, specs)
    form.frame.pack(fill="both", padx=20, pady=16)
    result: dict[str, str] = {}

    def accept() -> None:
        """Accept."""
        result.update(form.values())
        dialog.destroy()

    buttons = ttk.Frame(dialog)
    buttons.pack(fill="x", padx=20, pady=(0, 16))
    ttk.Button(buttons, text="取消", command=dialog.destroy).pack(side="right")
    ttk.Button(buttons, text="确定", command=accept).pack(side="right", padx=8)
    dialog.grab_set()
    parent.wait_window(dialog)
    return result or None


def show_text(parent, title: str, text: str) -> None:
    """Display longer activity details without putting storage formats in the UI."""
    dialog = tk.Toplevel(parent)
    dialog.title(title)
    dialog.geometry("720x480")
    widget = tk.Text(dialog, wrap="word", padx=18, pady=18)
    widget.insert("1.0", text)
    widget.configure(state="disabled")
    widget.pack(fill="both", expand=True)
