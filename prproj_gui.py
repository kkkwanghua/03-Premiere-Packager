#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Premiere Packager GUI
与 04-Video-Remux / 06-PRRelink 统一采用 macOS 原生 aqua 主题、纯标准库 tkinter 与原生拖放。
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading
import time
import traceback
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from tkinter.scrolledtext import ScrolledText

import drop_target
from prproj_core import (
    InsufficientDiskSpaceError,
    PACKAGED_MEDIA_DIR_NAME,
    PreflightPermissionError,
    TargetConflictGroup,
    cleanup_partial_file,
    detect_target_conflicts,
    execute_copy_package,
    format_bytes,
    list_sequences,
    manifest_status,
    manifest_status_label,
    normalize_dropped_path,
    normalize_size_bytes,
    path_contains_filter_keyword,
    scan_sequence_media,
)
from version import __version__

APP_NAME = "Premiere Packager"
APP_VERSION = __version__
WINDOW_TITLE = f"{APP_NAME} v{APP_VERSION}"


def open_in_file_manager(path: str | Path) -> bool:
    target = Path(path)
    if target.is_file():
        target = target.parent
    if not target.exists():
        return False
    try:
        if sys.platform == "darwin":
            subprocess.Popen(["open", str(target)])
        elif sys.platform.startswith("win"):
            os.startfile(str(target))  # type: ignore[attr-defined]
        else:
            subprocess.Popen(["xdg-open", str(target)])
        return True
    except OSError:
        return False


def build_sequence_labels(sequences: list[dict]) -> list[str]:
    name_counts: dict[str, int] = {}
    exact_names = {item["name"] for item in sequences}
    for item in sequences:
        name_counts[item["name"]] = name_counts.get(item["name"], 0) + 1
    labels: list[str] = []
    for item in sequences:
        label = item["name"]
        if name_counts[item["name"]] > 1:
            label = f"{item['name']}  ({item['uid'][:8]})"
        related_base = next(
            (
                exact
                for exact in sorted(exact_names, key=len)
                if exact != item["name"] and item["name"].startswith(exact)
            ),
            None,
        )
        has_related_variants = any(
            other["name"] != item["name"] and other["name"].startswith(item["name"])
            for other in sequences
        )
        if related_base:
            relation = "派生自" if item["name"].startswith(f"{related_base}-") else "相关于"
            label = f"{relation} {related_base}: {label}"
        elif has_related_variants:
            label = f"{label}  [主序列]"
        labels.append(label)
    return labels


def filter_visible_manifest_items(
    items: list[dict],
    exclude_keywords: list[str],
    hide_missing: bool,
) -> list[dict]:
    """独立处理「排除关键字」与「隐藏离线素材」，互不误伤。"""
    visible: list[dict] = []
    has_keywords = bool(exclude_keywords)
    for item in items:
        if has_keywords and item.get("filteredRename"):
            continue
        if hide_missing and item.get("missing"):
            continue
        visible.append(item)
    return visible


class ConflictResolutionDialog(tk.Toplevel):
    """扁平模式同名素材冲突确认对话框（原生风格）。"""

    def __init__(self, master: tk.Misc, conflicts: list[TargetConflictGroup]) -> None:
        super().__init__(master)
        self.title("检测到同名素材冲突")
        self.transient(master)  # type: ignore[arg-type]
        self.resizable(True, True)
        self.minsize(640, 380)
        self.result: str | None = None

        total_files = sum(len(group.items) for group in conflicts)

        container = ttk.Frame(self, padding=14)
        container.pack(fill="both", expand=True)

        ttk.Label(
            container,
            text=f"扁平拷贝模式下发现 {len(conflicts)} 组同名冲突（共涉及 {total_files} 个不同素材文件）",
            font=("PingFang SC", 13, "bold"),
        ).pack(anchor="w")
        ttk.Label(
            container,
            text=(
                "如果不处理，同名素材在 Media/ 目录下会发生静默跳过或覆盖丢失。\n"
                "请选择处理方式（推荐自动重命名去重，或改用保留原目录结构）："
            ),
            wraplength=600,
        ).pack(anchor="w", pady=(6, 10))

        preview = ScrolledText(container, height=11, wrap="word", font=("Menlo", 11))
        preview.pack(fill="both", expand=True, pady=(0, 12))
        lines: list[str] = []
        for idx, group in enumerate(conflicts[:50], start=1):
            base_name = os.path.basename(group.target_path)
            lines.append(f"[{idx}] 冲突文件名：{base_name}（{len(group.items)} 个文件）")
            for item in group.items:
                lines.append(f"    • {item.get('path', '')}")
        if len(conflicts) > 50:
            lines.append(f"... 其余 {len(conflicts) - 50} 组冲突未展开。")
        preview.insert("1.0", "\n".join(lines))
        preview.configure(state="disabled")

        btn_row = ttk.Frame(container)
        btn_row.pack(fill="x")
        ttk.Button(
            btn_row,
            text="自动重命名去重（推荐）",
            command=lambda: self._choose("dedupe"),
        ).pack(side="left")
        ttk.Button(
            btn_row,
            text="改用保留原目录结构",
            command=lambda: self._choose("preserve_structure"),
        ).pack(side="left", padx=(8, 0))
        ttk.Button(
            btn_row,
            text="取消",
            command=lambda: self._choose(None),
        ).pack(side="right")

        self.protocol("WM_DELETE_WINDOW", lambda: self._choose(None))
        self.grab_set()
        self.update_idletasks()
        self._center_on_master(master)

    def _center_on_master(self, master: tk.Misc) -> None:
        try:
            mx = master.winfo_rootx()
            my = master.winfo_rooty()
            mw = master.winfo_width()
            mh = master.winfo_height()
            w = max(self.winfo_width(), 680)
            h = max(self.winfo_height(), 420)
            x = max(20, mx + (mw - w) // 2)
            y = max(20, my + (mh - h) // 2)
            self.geometry(f"{w}x{h}+{x}+{y}")
        except tk.TclError:
            pass

    def _choose(self, value: str | None) -> None:
        self.result = value
        self.destroy()


class PRProjPackagerApp(ttk.Frame):
    def __init__(self, master: tk.Tk) -> None:
        super().__init__(master, padding=12)
        self.master.title(WINDOW_TITLE)

        screen_w = self.master.winfo_screenwidth()
        screen_h = self.master.winfo_screenheight()
        init_w = min(1080, max(900, screen_w - 80))
        init_h = min(780, max(640, screen_h - 100))
        self.master.geometry(f"{init_w}x{init_h}")
        self.master.minsize(880, 620)

        self._configure_native_theme()
        self._build_app_menu()

        self.project_path = tk.StringVar()
        self.sequence_label = tk.StringVar()
        self.sequence_uid = tk.StringVar()
        self.include_nested = tk.BooleanVar(value=True)
        self.destination_dir = tk.StringVar()
        self.preserve_structure = tk.BooleanVar(value=False)
        self.overwrite = tk.BooleanVar(value=False)
        self.exclude_keyword = tk.StringVar(value="Rename")
        self.hide_missing = tk.BooleanVar(value=False)

        self.status_var = tk.StringVar(value="就绪")
        self.sequence_summary = tk.StringVar(value="尚未读取序列")
        self.manifest_summary = tk.StringVar(value="尚未生成素材清单")
        self.progress_summary = tk.StringVar(value="0.0%")

        self.sequences: list[dict] = []
        self.sequence_labels: list[str] = []
        self.manifest_items: list[dict] = []
        self._manifest_by_id: dict[str, dict] = {}
        self.exclude_keywords: list[str] = []
        self._sort_col: str | None = None
        self._sort_reverse: bool = False

        self.event_queue: queue.Queue[tuple[str, object]] = queue.Queue()
        self.worker_thread: threading.Thread | None = None
        self.active_task_kind: str | None = None
        self.is_busy = False
        self.copy_cancel_event = threading.Event()
        self._active_partials: set[str] = set()
        self._active_partials_lock = threading.Lock()
        self._last_drop_signature: tuple[str, float] = ("", 0.0)
        self._closing = False

        self.progress_value = tk.DoubleVar(value=0.0)
        self.project_entry: ttk.Entry | None = None
        self.choose_project_btn: ttk.Button | None = None
        self.destination_entry: ttk.Entry | None = None
        self.choose_dest_btn: ttk.Button | None = None
        self.sequence_combo: ttk.Combobox | None = None
        self.include_nested_cb: ttk.Checkbutton | None = None
        self.preserve_cb: ttk.Checkbutton | None = None
        self.overwrite_cb: ttk.Checkbutton | None = None
        self.scan_button: ttk.Button | None = None
        self.copy_button: ttk.Button | None = None
        self.open_dest_btn: ttk.Button | None = None
        self.log_toggle_btn: ttk.Button | None = None
        self.log_frame: ttk.LabelFrame | None = None
        self.bottom_prog_frame: ttk.Frame | None = None
        self.log_visible = False
        self.keyword_entry: ttk.Entry | None = None
        self.add_keyword_btn: ttk.Button | None = None
        self.keyword_chip_frame: ttk.Frame | None = None
        self.select_all_btn: ttk.Button | None = None
        self.select_none_btn: ttk.Button | None = None
        self.invert_btn: ttk.Button | None = None
        self.hide_missing_cb: ttk.Checkbutton | None = None
        self.package_progress: ttk.Progressbar | None = None

        self._base_headings = {
            "selected": ("选", 42),
            "name": ("文件名", 230),
            "size": ("大小", 88),
            "status_label": ("状态", 72),
            "path": ("完整路径", 520),
        }

        self.pack(fill="both", expand=True)
        self._build_ui()
        self.master.protocol("WM_DELETE_WINDOW", self._on_window_close)
        self.log(f"{WINDOW_TITLE} 已就绪（纯 Python 解析核心，无需 Node.js / tkinterdnd2）。")
        self.after(150, self._setup_drop_targets)
        self.after(100, self._poll_queue)

    def _configure_native_theme(self) -> None:
        style = ttk.Style()
        try:
            available = style.theme_names()
            for pref in ("aqua", "clam", "vista", "default"):
                if pref in available:
                    style.theme_use(pref)
                    break
        except tk.TclError:
            pass

    def _build_app_menu(self) -> None:
        try:
            menubar = tk.Menu(self.master)
            app_menu = tk.Menu(menubar, tearoff=0)
            app_menu.add_command(label=f"关于 {APP_NAME}", command=self._show_about)
            app_menu.add_separator()
            app_menu.add_command(label="退出", command=self._on_window_close)
            menubar.add_cascade(label=APP_NAME, menu=app_menu)

            help_menu = tk.Menu(menubar, tearoff=0)
            help_menu.add_command(label=f"关于 {APP_NAME}", command=self._show_about)
            menubar.add_cascade(label="帮助", menu=help_menu)
            self.master.config(menu=menubar)
        except tk.TclError:
            pass

    def _show_about(self) -> None:
        messagebox.showinfo(
            "关于",
            (
                f"{APP_NAME}\n\n"
                f"版本：v{APP_VERSION}\n"
                "功能：解析 Premiere Pro 工程序列素材清单并安全打包复制\n"
                "输出：Media/（素材）、Project/（原样工程副本）、media_copy_report.json"
            ),
            parent=self.master,
        )

    # ------------------------- UI（对齐 04 / 06 原生风格）-------------------------
    def _build_ui(self) -> None:
        # ── 1. 工程与路径 ──
        path_frame = ttk.LabelFrame(self, text="① 选择工程与输出路径", padding=10)
        path_frame.pack(fill="x", expand=False)
        path_frame.columnconfigure(1, weight=1)

        ttk.Label(path_frame, text="Premiere 工程：").grid(row=0, column=0, sticky="w", pady=(0, 6))
        self.project_entry = ttk.Entry(path_frame, textvariable=self.project_path)
        self.project_entry.grid(row=0, column=1, sticky="ew", padx=(4, 8), pady=(0, 6))
        self.choose_project_btn = ttk.Button(path_frame, text="选择工程…", command=self.choose_project)
        self.choose_project_btn.grid(row=0, column=2, pady=(0, 6))

        ttk.Label(path_frame, text="目标文件夹：").grid(row=1, column=0, sticky="w", pady=(0, 4))
        self.destination_entry = ttk.Entry(path_frame, textvariable=self.destination_dir)
        self.destination_entry.grid(row=1, column=1, sticky="ew", padx=(4, 8), pady=(0, 4))
        self.choose_dest_btn = ttk.Button(path_frame, text="选择文件夹…", command=self.choose_destination)
        self.choose_dest_btn.grid(row=1, column=2, pady=(0, 4))

        ttk.Label(
            path_frame,
            text="提示：可将 .prproj 拖入工程栏、将文件夹拖入目标栏；打包自动创建 Media/、Project/（原样工程副本）与报告",
            foreground="#777",
        ).grid(row=2, column=1, columnspan=2, sticky="w", padx=(4, 0))

        # ── 2. 序列与打包选项 ──
        opt_frame = ttk.LabelFrame(self, text="② 序列与打包选项", padding=10)
        opt_frame.pack(fill="x", expand=False, pady=(8, 0))
        opt_frame.columnconfigure(1, weight=1)

        ttk.Label(opt_frame, text="目标序列：").grid(row=0, column=0, sticky="w", pady=(0, 6))
        seq_row = ttk.Frame(opt_frame)
        seq_row.grid(row=0, column=1, sticky="ew", padx=(4, 0), pady=(0, 6))
        seq_row.columnconfigure(0, weight=1)
        self.sequence_combo = ttk.Combobox(
            seq_row,
            textvariable=self.sequence_label,
            state="readonly",
            values=[],
        )
        self.sequence_combo.grid(row=0, column=0, sticky="ew")
        self.sequence_combo.bind("<<ComboboxSelected>>", self._on_sequence_selected)
        ttk.Label(seq_row, textvariable=self.sequence_summary, foreground="#666").grid(
            row=0, column=1, sticky="w", padx=(12, 0)
        )

        ttk.Label(opt_frame, text="打包选项：").grid(row=1, column=0, sticky="w")
        checks_row = ttk.Frame(opt_frame)
        checks_row.grid(row=1, column=1, sticky="w", padx=(4, 0))
        self.include_nested_cb = ttk.Checkbutton(
            checks_row, text="递归包含嵌套序列底层素材", variable=self.include_nested
        )
        self.include_nested_cb.pack(side="left")
        self.preserve_cb = ttk.Checkbutton(
            checks_row, text="保留原目录结构", variable=self.preserve_structure
        )
        self.preserve_cb.pack(side="left", padx=(16, 0))
        self.overwrite_cb = ttk.Checkbutton(
            checks_row, text="覆盖已有文件", variable=self.overwrite
        )
        self.overwrite_cb.pack(side="left", padx=(16, 0))

        # ── 3. 操作按钮条 ──
        action_bar = ttk.Frame(self, padding=(0, 8, 0, 4))
        action_bar.pack(fill="x", expand=False)
        self.scan_button = ttk.Button(action_bar, text="生成素材清单", command=self.scan_media)
        self.scan_button.pack(side="left")
        self.copy_button = ttk.Button(action_bar, text="开始打包", command=self.on_copy_button)
        self.copy_button.pack(side="left", padx=(8, 0))
        self.open_dest_btn = ttk.Button(action_bar, text="打开输出目录", command=self.open_destination)
        self.open_dest_btn.pack(side="left", padx=(8, 0))
        self.log_toggle_btn = ttk.Button(action_bar, text="显示日志", command=self.toggle_log_panel)
        self.log_toggle_btn.pack(side="left", padx=(8, 0))
        ttk.Label(action_bar, textvariable=self.status_var, foreground="#0a7").pack(side="right", padx=(8, 0))

        # ── 5. 底部常驻进度条 + 默认隐藏的日志 / 报告区 ──
        self.bottom_prog_frame = ttk.Frame(self, padding=(0, 6, 0, 0))
        self.bottom_prog_frame.pack(side="bottom", fill="x", expand=False)
        self.package_progress = ttk.Progressbar(
            self.bottom_prog_frame,
            mode="determinate",
            variable=self.progress_value,
            maximum=100,
        )
        self.package_progress.pack(side="left", fill="x", expand=True, padx=(0, 10))
        ttk.Label(self.bottom_prog_frame, textvariable=self.progress_summary, foreground="#666").pack(side="right")

        self.log_frame = ttk.LabelFrame(self, text="日志 / 报告", padding=8)
        log_header = ttk.Frame(self.log_frame)
        log_header.pack(fill="x", expand=False, pady=(0, 4))
        ttk.Button(log_header, text="清空日志", command=self.clear_log).pack(side="right")
        self.log_output = ScrolledText(self.log_frame, height=6, wrap="word", font=("Menlo", 11))
        self.log_output.pack(fill="both", expand=True)

        # ── 4. 素材清单（主体拉伸区）──
        manifest_frame = ttk.LabelFrame(self, text="③ 素材清单", padding=8)
        manifest_frame.pack(side="top", fill="both", expand=True, pady=(4, 0))

        filter_bar = ttk.Frame(manifest_frame)
        filter_bar.pack(fill="x", expand=False, pady=(0, 4))
        self.select_all_btn = ttk.Button(filter_bar, text="全选", command=self.select_all_visible)
        self.select_all_btn.pack(side="left")
        self.select_none_btn = ttk.Button(filter_bar, text="全不选", command=self.select_none_visible)
        self.select_none_btn.pack(side="left", padx=(4, 0))
        self.invert_btn = ttk.Button(filter_bar, text="反选", command=self.invert_visible)
        self.invert_btn.pack(side="left", padx=(4, 12))

        ttk.Label(filter_bar, text="排除关键字：").pack(side="left")
        self.keyword_entry = ttk.Entry(filter_bar, textvariable=self.exclude_keyword, width=14)
        self.keyword_entry.pack(side="left", padx=(2, 4))
        self.keyword_entry.bind("<Return>", lambda _e: self.add_exclude_keyword())
        self.add_keyword_btn = ttk.Button(filter_bar, text="添加排除", command=self.add_exclude_keyword)
        self.add_keyword_btn.pack(side="left", padx=(0, 6))

        self.keyword_chip_frame = ttk.Frame(filter_bar)
        self.keyword_chip_frame.pack(side="left", fill="x", expand=True)
        self._refresh_keyword_chips()

        self.hide_missing_cb = ttk.Checkbutton(
            filter_bar,
            text="隐藏离线素材",
            variable=self.hide_missing,
            command=self.refresh_manifest_tree,
        )
        self.hide_missing_cb.pack(side="right", padx=(8, 0))

        summary_bar = ttk.Frame(manifest_frame)
        summary_bar.pack(fill="x", expand=False, pady=(0, 4))
        ttk.Label(summary_bar, textvariable=self.manifest_summary).pack(side="left")
        ttk.Label(summary_bar, text="点击勾选 · 空格切换 · 点击表头排序", foreground="#888").pack(side="right")

        tree_wrap = ttk.Frame(manifest_frame)
        tree_wrap.pack(fill="both", expand=True)
        tree_wrap.columnconfigure(0, weight=1)
        tree_wrap.rowconfigure(0, weight=1)

        cols = ("selected", "name", "size", "status_label", "path")
        self.manifest_tree = ttk.Treeview(tree_wrap, columns=cols, show="headings", height=9)
        for col in cols:
            title, width = self._base_headings[col]
            if col == "selected":
                self.manifest_tree.heading(col, text=title)
            else:
                self.manifest_tree.heading(col, text=title, command=lambda c=col: self._sort_by(c))
            anchor = "center" if col in ("selected", "status_label") else "e" if col == "size" else "w"
            self.manifest_tree.column(col, width=width, anchor=anchor, stretch=(col == "path"))

        y_scroll = ttk.Scrollbar(tree_wrap, orient="vertical", command=self.manifest_tree.yview)
        x_scroll = ttk.Scrollbar(tree_wrap, orient="horizontal", command=self.manifest_tree.xview)
        self.manifest_tree.configure(yscrollcommand=y_scroll.set, xscrollcommand=x_scroll.set)
        self.manifest_tree.grid(row=0, column=0, sticky="nsew")
        y_scroll.grid(row=0, column=1, sticky="ns")
        x_scroll.grid(row=1, column=0, sticky="ew")

        # 浅色/深色模式均清晰可读的标签配色
        self.manifest_tree.tag_configure("missing", foreground="#d9534f")
        self.manifest_tree.tag_configure("filtered_rename", foreground="#888888")
        self.manifest_tree.tag_configure("normal", foreground="#888888")
        self.manifest_tree.bind("<Button-1>", self._on_manifest_click)
        self.manifest_tree.bind("<space>", self._toggle_selected_row)

    # ------------------------- 日志与状态 -------------------------
    def log(self, message: str) -> None:
        self.log_output.insert("end", f"{message}\n")
        self.log_output.see("end")

    def clear_log(self) -> None:
        self.log_output.delete("1.0", "end")

    def toggle_log_panel(self) -> None:
        if self.log_frame is None or self.log_toggle_btn is None or self.bottom_prog_frame is None:
            return
        self.log_visible = not self.log_visible
        if self.log_visible:
            self.log_frame.pack(
                side="bottom",
                fill="x",
                expand=False,
                pady=(6, 0),
                after=self.bottom_prog_frame,
            )
            self.log_toggle_btn.configure(text="隐藏日志")
            self.log_output.see("end")
        else:
            self.log_frame.pack_forget()
            self.log_toggle_btn.configure(text="显示日志")

    def _set_controls_locked(self, locked: bool) -> None:
        state_entry = "disabled" if locked else "normal"
        state_combo = "disabled" if locked else "readonly"
        for widget in (
            self.project_entry,
            self.choose_project_btn,
            self.destination_entry,
            self.choose_dest_btn,
            self.include_nested_cb,
            self.preserve_cb,
            self.overwrite_cb,
            self.scan_button,
            self.keyword_entry,
            self.add_keyword_btn,
            self.select_all_btn,
            self.select_none_btn,
            self.invert_btn,
            self.hide_missing_cb,
        ):
            if widget is not None:
                widget.configure(state=state_entry)
        if self.sequence_combo is not None:
            self.sequence_combo.configure(state=state_combo)
        if self.keyword_chip_frame is not None:
            for child in self.keyword_chip_frame.winfo_children():
                if isinstance(child, ttk.Button):
                    child.configure(state=state_entry)

    def set_busy(self, busy: bool, status: str, *, determinate: bool = False) -> None:
        self.is_busy = busy
        self.status_var.set(status)
        self._set_controls_locked(busy)
        try:
            self.master.configure(cursor="watch" if busy else "")
        except tk.TclError:
            pass
        if self.scan_button is not None:
            if busy and self.active_task_kind == "scan":
                self.scan_button.configure(text="正在生成…")
            else:
                self.scan_button.configure(text="生成素材清单")
        if self.copy_button is not None and self.active_task_kind != "copy":
            self.copy_button.configure(state="disabled" if busy else "normal")
        if self.package_progress is None:
            return
        if busy:
            self.package_progress.configure(mode="determinate" if determinate else "indeterminate")
            if determinate:
                self.package_progress.stop()
            else:
                self.progress_value.set(0.0)
                self.progress_summary.set(status)
                self.package_progress.start(10)
        else:
            self.package_progress.stop()
            self.package_progress.configure(mode="determinate")

    def reset_progress_display(self) -> None:
        self.progress_value.set(0.0)
        self.progress_summary.set("0.0%")

    def update_progress_display(
        self,
        percent: float,
        message: str = "",
        *,
        determinate: bool | None = None,
    ) -> None:
        if self.package_progress is not None and determinate is not None:
            if determinate:
                self.package_progress.stop()
                self.package_progress.configure(mode="determinate")
            else:
                self.package_progress.configure(mode="indeterminate")
                self.package_progress.start(10)
        bounded = max(0.0, min(percent, 100.0))
        self.progress_value.set(bounded)
        self.progress_summary.set(message or f"{bounded:.1f}%")
        if message:
            self.status_var.set(message)
            if self.active_task_kind == "scan":
                self.manifest_summary.set(message)

    def set_copy_button_state(self, mode: str) -> None:
        if not self.copy_button:
            return
        if mode == "copying":
            self.copy_button.configure(text="停止打包", command=self.on_copy_button, state="normal")
            return
        if mode == "stopping":
            self.copy_button.configure(text="正在停止…", command=self.on_copy_button, state="disabled")
            return
        self.copy_button.configure(text="开始打包", command=self.on_copy_button, state="normal")

    # ------------------------- 路径与拖放 -------------------------
    def choose_project(self) -> None:
        if self.is_busy:
            return
        selected = filedialog.askopenfilename(
            title="选择 Premiere 工程",
            filetypes=[("Premiere Project", "*.prproj"), ("All Files", "*.*")],
        )
        if not selected:
            return
        self.project_path.set(selected)
        self.clear_manifest()
        self.log(f"已选择工程：{selected}")
        self.load_sequences()

    def choose_destination(self) -> None:
        if self.is_busy:
            return
        selected = filedialog.askdirectory(title="选择素材输出目录")
        if selected:
            self.destination_dir.set(selected)

    def open_destination(self) -> None:
        dest = self.destination_dir.get().strip()
        if not dest:
            messagebox.showinfo("提示", "请先选择目标文件夹。", parent=self.master)
            return
        if not os.path.exists(dest):
            messagebox.showinfo("提示", f"目标目录尚不存在：\n{dest}", parent=self.master)
            return
        if not open_in_file_manager(dest):
            messagebox.showwarning("无法打开目录", f"无法打开目标目录：\n{dest}", parent=self.master)

    def _setup_drop_targets(self) -> None:
        if self._closing:
            return

        def _make_drop_cb(target_kind: str):
            def _cb(paths: tuple[str, ...]) -> None:
                try:
                    self.event_queue.put(("native_drop", {"target": target_kind, "paths": paths}))
                except Exception:
                    pass

            return _cb

        ok_proj = False
        ok_dest = False
        if self.project_entry is not None:
            ok_proj = drop_target.enable_drop(self.master, self.project_entry, _make_drop_cb("project"))
        if self.destination_entry is not None:
            ok_dest = drop_target.enable_drop(self.master, self.destination_entry, _make_drop_cb("destination"))
        if ok_proj or ok_dest:
            self.log("已启用 macOS 原生拖放：可将 .prproj 拖入工程栏，或将文件夹拖入目标栏。")

    def _dedupe_drop_event(self, signature: str) -> bool:
        now = time.monotonic()
        if signature == self._last_drop_signature[0] and now - self._last_drop_signature[1] < 0.5:
            return True
        self._last_drop_signature = (signature, now)
        return False

    def _handle_native_drop(self, target_kind: str, raw_paths: tuple[str, ...]) -> None:
        if self.is_busy:
            self.log("任务执行中，已忽略拖放操作。")
            return
        normalized = tuple(p for p in (normalize_dropped_path(raw) for raw in raw_paths) if p)
        if not normalized:
            return
        sig = f"{target_kind}|{'|'.join(normalized)}"
        if self._dedupe_drop_event(sig):
            return

        if target_kind == "project":
            project_paths = [p for p in normalized if Path(p).suffix.lower() == ".prproj"]
            if not project_paths:
                self.log("已忽略拖入内容：工程栏仅接受 .prproj 文件。")
                return
            selected = project_paths[0]
            self.project_path.set(selected)
            self.clear_manifest()
            self.log(f"已拖入工程：{selected}")
            if len(project_paths) > 1:
                self.log(f"本次拖放包含多个工程，已取第一个，共忽略 {len(project_paths) - 1} 个。")
            self.load_sequences()
            return

        if target_kind == "destination":
            directories = [p for p in normalized if os.path.isdir(p)]
            if not directories:
                self.log("已忽略拖入内容：目标栏仅接受文件夹。")
                return
            selected = directories[0]
            self.destination_dir.set(selected)
            self.log(f"已拖入目标文件夹：{selected}")
            if len(directories) > 1:
                self.log(f"本次拖放包含多个文件夹，已取第一个，共忽略 {len(directories) - 1} 个。")

    # ------------------------- 序列与清单 -------------------------
    def clear_manifest(self) -> None:
        self.manifest_items = []
        self._manifest_by_id = {}
        self.exclude_keywords = []
        self._refresh_keyword_chips()
        self.refresh_manifest_tree()

    def _build_sequence_summary(self, sequences: list[dict]) -> str:
        if not sequences:
            return "未在工程中发现序列"
        return f"共 {len(sequences)} 条序列"

    def _resolve_selected_sequence_uid(self) -> str:
        if self.sequence_combo is not None:
            index = self.sequence_combo.current()
            if 0 <= index < len(self.sequences):
                uid = self.sequences[index]["uid"]
                self.sequence_uid.set(uid)
                return uid
        label = self.sequence_label.get().strip()
        if label and label in self.sequence_labels:
            idx = self.sequence_labels.index(label)
            if 0 <= idx < len(self.sequences):
                uid = self.sequences[idx]["uid"]
                self.sequence_uid.set(uid)
                return uid
        return self.sequence_uid.get().strip()

    def _on_sequence_selected(self, _event=None) -> None:
        if self.is_busy:
            return
        self._resolve_selected_sequence_uid()
        self.clear_manifest()

    def _visible_manifest_items(self) -> list[dict]:
        return filter_visible_manifest_items(
            self.manifest_items,
            self.exclude_keywords,
            self.hide_missing.get(),
        )

    def _refresh_keyword_chips(self) -> None:
        if self.keyword_chip_frame is None:
            return
        for child in self.keyword_chip_frame.winfo_children():
            child.destroy()
        if not self.exclude_keywords:
            return
        btn_state = "disabled" if self.is_busy else "normal"
        for keyword in self.exclude_keywords:
            ttk.Button(
                self.keyword_chip_frame,
                text=f"{keyword} ×",
                state=btn_state,
                command=lambda value=keyword: self.remove_exclude_keyword(value),
            ).pack(side="left", padx=(0, 4))

    def _recalculate_item_state(self, item: dict) -> None:
        matched_keywords = [
            keyword
            for keyword in self.exclude_keywords
            if path_contains_filter_keyword(item.get("path", ""), keyword)
        ]
        item["filteredKeywords"] = matched_keywords
        item["filteredRename"] = bool(matched_keywords)
        base_selected = bool(item.get("baseSelected"))
        item["selected"] = base_selected and not item.get("missing") and not matched_keywords
        item["status"] = manifest_status(item)

    def _apply_exclude_keywords(self) -> None:
        for item in self.manifest_items:
            self._recalculate_item_state(item)
        self.refresh_manifest_tree()

    def _sort_by(self, col: str) -> None:
        if self._sort_col == col:
            self._sort_reverse = not self._sort_reverse
        else:
            self._sort_col = col
            self._sort_reverse = False

        for c, (base_title, _w) in self._base_headings.items():
            if c == "selected":
                continue
            suffix = (" ↓" if self._sort_reverse else " ↑") if c == self._sort_col else ""
            self.manifest_tree.heading(c, text=f"{base_title}{suffix}")

        self.refresh_manifest_tree()

    def _sorted_items(self, items: list[dict]) -> list[dict]:
        if not self._sort_col:
            return items
        col = self._sort_col
        if col == "size":
            key_fn = lambda it: normalize_size_bytes(it.get("sizeBytes"))
        elif col == "status_label":
            key_fn = lambda it: manifest_status_label(it)
        elif col == "name":
            key_fn = lambda it: str(it.get("name", "")).casefold()
        else:
            key_fn = lambda it: str(it.get("path", "")).casefold()
        return sorted(items, key=key_fn, reverse=self._sort_reverse)

    @staticmethod
    def _row_values_for_item(item: dict) -> tuple[str, str, str, str, str]:
        check_text = "—" if item.get("missing") else "✓" if item.get("selected") else ""
        size_text = "—" if item.get("missing") else format_bytes(item.get("sizeBytes"))
        status_text = manifest_status_label(item)
        return (
            check_text,
            item.get("name", ""),
            size_text,
            status_text,
            item.get("path", ""),
        )

    def _update_manifest_row(self, row_id: str) -> None:
        item = self._manifest_by_id.get(row_id)
        if item is None or not self.manifest_tree.exists(row_id):
            return
        status = manifest_status(item)
        item["status"] = status
        tags = (status,) if status != "selected" else ()
        self.manifest_tree.item(row_id, values=self._row_values_for_item(item), tags=tags)

    def _update_manifest_summary(self, visible_items: list[dict] | None = None) -> None:
        if visible_items is None:
            visible_items = self._visible_manifest_items()
        if not self.manifest_items:
            self.manifest_summary.set("尚未生成素材清单")
            return
        selected_count = sum(1 for item in self.manifest_items if item.get("selected"))
        missing_count = sum(1 for item in self.manifest_items if item.get("missing"))
        filtered_count = sum(1 for item in self.manifest_items if item.get("filteredRename"))
        selected_size = sum(
            normalize_size_bytes(item.get("sizeBytes"))
            for item in self.manifest_items
            if item.get("selected")
        )
        visible_size = sum(normalize_size_bytes(item.get("sizeBytes")) for item in visible_items)
        parts = [
            f"显示 {len(visible_items)}/{len(self.manifest_items)} 条 ({format_bytes(visible_size)})",
            f"已选可复制 {selected_count} 条 ({format_bytes(selected_size)})",
            f"离线 {missing_count} 条",
        ]
        if filtered_count > 0:
            parts.append(f"已排除 {filtered_count} 条")
        self.manifest_summary.set("  ·  ".join(parts))

    def refresh_manifest_tree(self) -> None:
        existing = self.manifest_tree.get_children()
        if existing:
            self.manifest_tree.delete(*existing)
        visible_items = self._sorted_items(self._visible_manifest_items())
        for item in visible_items:
            status = manifest_status(item)
            item["status"] = status
            tags = (status,) if status != "selected" else ()
            self.manifest_tree.insert(
                "",
                "end",
                iid=item["id"],
                values=self._row_values_for_item(item),
                tags=tags,
            )
        self._update_manifest_summary(visible_items)

    def _toggle_item_selection(self, row_id: str) -> bool:
        item = self._manifest_by_id.get(row_id)
        if item is None or item.get("missing") or item.get("filteredRename"):
            return False
        item["baseSelected"] = not bool(item.get("baseSelected"))
        self._recalculate_item_state(item)
        self._update_manifest_row(row_id)
        return True

    def _on_manifest_click(self, event) -> str | None:
        if self.is_busy:
            return "break"
        if self.manifest_tree.identify_region(event.x, event.y) != "cell":
            return None
        row_id = self.manifest_tree.identify_row(event.y)
        column_id = self.manifest_tree.identify_column(event.x)
        if row_id and column_id == "#1":
            if self._toggle_item_selection(row_id):
                self._update_manifest_summary()
            return "break"
        return None

    def _toggle_selected_row(self, _event=None) -> str | None:
        if self.is_busy:
            return "break"
        selected_rows = self.manifest_tree.selection() or (
            (self.manifest_tree.focus(),) if self.manifest_tree.focus() else ()
        )
        if not selected_rows:
            return None
        changed = False
        for row_id in selected_rows:
            if self._toggle_item_selection(row_id):
                changed = True
        if changed:
            self._update_manifest_summary()
        return "break"

    def select_all_visible(self) -> None:
        if self.is_busy:
            return
        visible_items = self._visible_manifest_items()
        for item in visible_items:
            if item.get("missing") or item.get("filteredRename"):
                continue
            item["baseSelected"] = True
            self._recalculate_item_state(item)
            self._update_manifest_row(item["id"])
        self._update_manifest_summary(visible_items)

    def select_none_visible(self) -> None:
        if self.is_busy:
            return
        visible_items = self._visible_manifest_items()
        for item in visible_items:
            if item.get("missing") or item.get("filteredRename"):
                continue
            item["baseSelected"] = False
            self._recalculate_item_state(item)
            self._update_manifest_row(item["id"])
        self._update_manifest_summary(visible_items)

    def invert_visible(self) -> None:
        if self.is_busy:
            return
        visible_items = self._visible_manifest_items()
        for item in visible_items:
            if item.get("missing") or item.get("filteredRename"):
                continue
            item["baseSelected"] = not bool(item.get("baseSelected"))
            self._recalculate_item_state(item)
            self._update_manifest_row(item["id"])
        self._update_manifest_summary(visible_items)

    def add_exclude_keyword(self) -> None:
        if self.is_busy:
            return
        keyword = self.exclude_keyword.get().strip()
        if not keyword:
            messagebox.showinfo("提示", "请先输入要排除的关键字。", parent=self.master)
            return
        lower_keywords = {value.lower() for value in self.exclude_keywords}
        if keyword.lower() in lower_keywords:
            self.log(f"排除词“{keyword}”已存在。")
            return
        changed = sum(
            1
            for item in self.manifest_items
            if not item.get("missing")
            and bool(item.get("baseSelected"))
            and not item.get("filteredRename")
            and path_contains_filter_keyword(item.get("path", ""), keyword)
        )
        self.exclude_keywords.append(keyword)
        self._refresh_keyword_chips()
        self._apply_exclude_keywords()
        kept_items = self._visible_manifest_items()
        kept_size = sum(normalize_size_bytes(item.get("sizeBytes")) for item in kept_items)
        self.log(
            f"已添加排除词“{keyword}”，本次新排除 {changed} 条；当前显示 {len(kept_items)} 条，合计 {format_bytes(kept_size)}。"
        )

    def remove_exclude_keyword(self, keyword: str) -> None:
        if self.is_busy:
            return
        self.exclude_keywords = [value for value in self.exclude_keywords if value != keyword]
        self._refresh_keyword_chips()
        self._apply_exclude_keywords()
        visible_items = self._visible_manifest_items()
        visible_size = sum(normalize_size_bytes(item.get("sizeBytes")) for item in visible_items)
        self.log(f"已移除排除词“{keyword}”；当前显示 {len(visible_items)} 条，合计 {format_bytes(visible_size)}。")

    # ------------------------- 后台任务 -------------------------
    def load_sequences(self) -> None:
        project_path = self.project_path.get().strip()
        if not project_path:
            messagebox.showinfo("提示", "请先选择工程文件。", parent=self.master)
            return
        self.sequence_summary.set("正在读取工程序列，请稍候…")
        self.log("正在读取工程序列，请稍候…")
        self._run_in_thread("正在读取序列…", self._load_sequences_task, project_path, task_kind="sequences")

    def scan_media(self) -> None:
        project_path = self.project_path.get().strip()
        if not project_path:
            messagebox.showinfo("提示", "请先选择工程文件。", parent=self.master)
            return
        seq_uid = self._resolve_selected_sequence_uid()
        if not seq_uid:
            messagebox.showinfo("提示", "请先选择序列。", parent=self.master)
            return
        seq_name = next((item["name"] for item in self.sequences if item["uid"] == seq_uid), seq_uid)
        include_nested = bool(self.include_nested.get())

        # 点击后立即给出醒目的视觉与日志反馈，避免素材在 NAS 上检查时显得无响应
        existing = self.manifest_tree.get_children()
        if existing:
            self.manifest_tree.delete(*existing)
        self.manifest_tree.insert(
            "",
            "end",
            iid="__scanning__",
            values=("…", f"正在扫描序列「{seq_name}」素材，请稍候…", "", "扫描中", ""),
            tags=("normal",),
        )
        self.manifest_summary.set(f"正在扫描序列「{seq_name}」素材清单，请稍候…")
        self.log(f"开始扫描序列「{seq_name}」的素材清单…")

        self._run_in_thread(
            f"正在扫描「{seq_name}」素材清单…",
            self._scan_media_task,
            project_path,
            seq_uid,
            include_nested,
            task_kind="scan",
        )

    def on_copy_button(self) -> None:
        if self.active_task_kind == "copy" and self.worker_thread and self.worker_thread.is_alive():
            self.request_stop_copy()
            return
        self.copy_selected_media()

    def _snapshot_manifest_payload(self) -> dict:
        seq_uid = self._resolve_selected_sequence_uid()
        sequence_name = next((item["name"] for item in self.sequences if item["uid"] == seq_uid), "")
        items = []
        for item in self.manifest_items:
            status = manifest_status(item)
            items.append(
                {
                    "id": item["id"],
                    "name": item["name"],
                    "path": item["path"],
                    "sizeBytes": normalize_size_bytes(item.get("sizeBytes")),
                    "missing": bool(item.get("missing")),
                    "filteredRename": bool(item.get("filteredRename")),
                    "filteredKeywords": list(item.get("filteredKeywords") or []),
                    "selected": bool(item.get("selected")),
                    "status": status,
                }
            )
        return {
            "projectPath": self.project_path.get().strip(),
            "sequenceUid": seq_uid,
            "sequenceName": sequence_name,
            "includeNested": bool(self.include_nested.get()),
            "items": items,
        }

    def copy_selected_media(self) -> None:
        if self.is_busy:
            return
        project_path = self.project_path.get().strip()
        if not project_path:
            messagebox.showinfo("提示", "请先选择工程文件。", parent=self.master)
            return
        destination = self.destination_dir.get().strip()
        if not destination:
            messagebox.showinfo("提示", "请选择素材输出目录。", parent=self.master)
            return
        if not self.manifest_items:
            messagebox.showinfo("提示", "请先生成素材清单。", parent=self.master)
            return

        manifest_snapshot = self._snapshot_manifest_payload()
        selected_items = [
            it
            for it in manifest_snapshot["items"]
            if it.get("selected") and not it.get("missing") and not it.get("filteredRename")
        ]
        if not selected_items:
            messagebox.showinfo("提示", "当前没有勾选可打包的素材。", parent=self.master)
            return

        preserve_structure = bool(self.preserve_structure.get())
        overwrite = bool(self.overwrite.get())
        conflict_resolution = "dedupe"

        if not preserve_structure:
            media_dir = os.path.join(destination, PACKAGED_MEDIA_DIR_NAME)
            conflicts = detect_target_conflicts(selected_items, media_dir, preserve_structure=False)
            if conflicts:
                dialog = ConflictResolutionDialog(self.master, conflicts)
                self.master.wait_window(dialog)
                if dialog.result is None:
                    self.log("检测到同名素材冲突，用户取消了本次打包。")
                    return
                conflict_resolution = dialog.result
                if conflict_resolution == "preserve_structure":
                    preserve_structure = True
                    self.preserve_structure.set(True)
                    self.log("已按用户选择切换为「保留原目录结构」以规避同名冲突。")
                else:
                    self.log(f"已按用户选择启用同名冲突自动去重（共 {len(conflicts)} 组冲突）。")

        self.copy_cancel_event = threading.Event()
        self.reset_progress_display()
        self.set_copy_button_state("copying")
        self._run_in_thread(
            "正在预检权限与磁盘空间…",
            self._copy_media_task,
            manifest_snapshot,
            destination,
            preserve_structure,
            overwrite,
            conflict_resolution,
            task_kind="copy",
            determinate=True,
        )

    def request_stop_copy(self) -> None:
        if self.active_task_kind != "copy" or not self.worker_thread or not self.worker_thread.is_alive():
            return
        self.copy_cancel_event.set()
        self.set_copy_button_state("stopping")
        self.status_var.set("正在停止打包…")
        self.log("收到停止打包请求，当前块写完后会清理临时文件并尽快停止。")

    def _on_window_close(self) -> None:
        if self.worker_thread and self.worker_thread.is_alive():
            if self.active_task_kind == "copy":
                if not messagebox.askyesno(
                    "正在打包",
                    "当前正在复制素材，确定要停止打包并退出吗？\n未完成的临时文件会被安全清理，原有目标文件不受影响。",
                    parent=self.master,
                ):
                    return
                self.copy_cancel_event.set()
            self._closing = True
            self.worker_thread.join(timeout=2.0)
        else:
            self._closing = True

        with self._active_partials_lock:
            leftovers = list(self._active_partials)
            self._active_partials.clear()
        for partial in leftovers:
            cleanup_partial_file(partial)

        self.master.destroy()

    def _run_in_thread(
        self,
        busy_text: str,
        func,
        *args,
        task_kind: str = "generic",
        determinate: bool = False,
    ) -> None:
        if self.worker_thread and self.worker_thread.is_alive():
            messagebox.showinfo("提示", "已有任务正在执行，请稍候。", parent=self.master)
            return
        self.active_task_kind = task_kind
        self.set_busy(True, busy_text, determinate=determinate)
        self.worker_thread = threading.Thread(target=self._worker, args=(func, args), daemon=True)
        self.worker_thread.start()

    def _worker(self, func, args) -> None:
        try:
            result = func(*args)
        except PreflightPermissionError as exc:
            self.event_queue.put(
                ("preflight_permission_error", {"sourcePath": exc.source_path, "detail": exc.detail})
            )
            return
        except InsufficientDiskSpaceError as exc:
            self.event_queue.put(
                (
                    "disk_space_error",
                    {
                        "freeBytes": exc.free_bytes,
                        "requiredBytes": exc.required_bytes,
                        "destination": exc.destination,
                        "message": str(exc),
                    },
                )
            )
            return
        except Exception as exc:  # noqa: BLE001
            self.event_queue.put(("error", {"message": str(exc), "traceback": traceback.format_exc()}))
            return
        self.event_queue.put(("success", result))

    def _poll_queue(self) -> None:
        if self._closing:
            return
        try:
            while True:
                event, payload = self.event_queue.get_nowait()
                try:
                    if event == "native_drop":
                        info = payload  # type: ignore[assignment]
                        self._handle_native_drop(info["target"], info["paths"])
                        continue
                    if event == "progress":
                        info = payload  # type: ignore[assignment]
                        self.update_progress_display(
                            info.get("percent", 0.0),
                            info.get("message", ""),
                            determinate=info.get("determinate"),
                        )
                        continue
                    if event == "preflight_permission_error":
                        info = payload  # type: ignore[assignment]
                        self.active_task_kind = None
                        self.set_busy(False, "没有素材盘访问权限")
                        self.set_copy_button_state("idle")
                        self.reset_progress_display()
                        self.log(f"权限预检失败：{info['sourcePath']} -> {info['detail']}")
                        messagebox.showerror(
                            "没有素材盘访问权限",
                            (
                                "应用无法读取素材盘中的文件，打包尚未开始。\n\n"
                                f"素材：{info['sourcePath']}\n错误：{info['detail']}\n\n"
                                "请打开「系统设置 > 隐私与安全性 > 文件与文件夹」或"
                                "「完全磁盘访问权限」，允许 Premiere Packager "
                                "访问可移动卷/网络卷，然后重新启动应用。"
                            ),
                            parent=self.master,
                        )
                        continue
                    if event == "disk_space_error":
                        info = payload  # type: ignore[assignment]
                        self.active_task_kind = None
                        self.set_busy(False, "目标磁盘空间不足")
                        self.set_copy_button_state("idle")
                        self.reset_progress_display()
                        self.log(info["message"])
                        messagebox.showwarning("目标磁盘空间不足", info["message"], parent=self.master)
                        continue
                    if event == "error":
                        info = payload  # type: ignore[assignment]
                        was_scan = self.active_task_kind == "scan"
                        self.active_task_kind = None
                        self.set_busy(False, "执行失败")
                        self.set_copy_button_state("idle")
                        self.reset_progress_display()
                        if was_scan:
                            self.refresh_manifest_tree()
                        self.log(info["traceback"])
                        messagebox.showerror("执行失败", info["message"], parent=self.master)
                        continue

                    next_status = self._handle_success(payload)  # type: ignore[arg-type]
                    self.active_task_kind = None
                    self.set_busy(False, next_status)
                    self.set_copy_button_state("idle")
                except Exception as exc:  # noqa: BLE001
                    self.active_task_kind = None
                    self.set_busy(False, "界面更新异常")
                    self.set_copy_button_state("idle")
                    self.log(traceback.format_exc())
                    messagebox.showerror("界面更新异常", str(exc), parent=self.master)
        except queue.Empty:
            pass
        finally:
            if not self._closing:
                self.after(100, self._poll_queue)

    def _handle_success(self, payload: dict) -> str:
        event_type = payload.get("event")
        data = payload.get("data")

        if event_type == "sequences":
            self.sequences = data
            self.sequence_labels = build_sequence_labels(data)
            if self.sequence_combo is not None:
                self.sequence_combo.configure(values=self.sequence_labels)
            self.sequence_summary.set(self._build_sequence_summary(data))
            self.clear_manifest()
            if data and self.sequence_combo is not None:
                self.sequence_combo.current(0)
                self.sequence_label.set(self.sequence_labels[0])
                self.sequence_uid.set(data[0]["uid"])
            else:
                self.sequence_label.set("")
                self.sequence_uid.set("")
            self.log(f"已读取 {len(data)} 条序列。")
            self.reset_progress_display()
            return f"已读取 {len(data)} 条序列"

        if event_type == "manifest":
            self.exclude_keywords = []
            self._refresh_keyword_chips()
            self.manifest_items = [
                {
                    "id": item["id"],
                    "name": item["name"],
                    "path": item["path"],
                    "sizeBytes": normalize_size_bytes(item.get("sizeBytes")),
                    "missing": bool(item.get("missing")),
                    "baseSelected": bool(item.get("selected")),
                    "filteredRename": bool(item.get("filteredRename")),
                    "filteredKeywords": [],
                    "selected": bool(item.get("selected")),
                }
                for item in data["items"]
            ]
            self._manifest_by_id = {item["id"]: item for item in self.manifest_items}
            self._apply_exclude_keywords()
            skipped_non_media = data.get("skippedNonMedia", 0)
            extra = f"（自动忽略 {skipped_non_media} 条合成/字幕/非文件项）" if skipped_non_media else ""
            self.log(
                f"已生成清单：{data['sequenceName']} — 共 {data['totals']['discovered']} 条，"
                f"可复制 {data['totals']['selected']} 条，离线 {data['totals']['missing']} 条。{extra}"
            )
            self.reset_progress_display()
            return f"已生成清单（{data['totals']['discovered']} 条）"

        if event_type == "copy":
            totals = data["totals"]
            permission_errors = totals.get("permissionErrors", 0)
            error_count = totals.get("errors", 0)
            project_errors = totals.get("projectErrors", 0)
            copied_count = totals.get("copied", 0)
            skipped_count = totals.get("skipped", 0)
            renamed_count = totals.get("renamedFromConflict", 0)
            copied_size = format_bytes(totals.get("copiedSizeBytes", 0))
            project_file = data.get("projectFile") or {}
            project_status = project_file.get("status", "unknown")

            summary_lines = [
                f"成功复制：{copied_count} 条（{copied_size}）",
                f"跳过：{skipped_count} 条",
                f"失败：{error_count} 条",
            ]
            if renamed_count > 0:
                summary_lines.append(f"同名自动重命名：{renamed_count} 条")
            summary_lines.extend(
                [
                    f"工程副本状态：{project_status}",
                    "",
                    f"素材目录：{data['mediaDir']}",
                    f"工程目录：{data['projectDir']}",
                    f"报告文件：{data['reportPath']}",
                ]
            )
            self.log("── 打包结果汇总 ──\n" + "\n".join(summary_lines))

            if permission_errors > 0:
                self.update_progress_display(100.0, f"打包结束（{permission_errors} 项无权限）")
                messagebox.showerror(
                    "没有素材盘访问权限",
                    (
                        f"有 {permission_errors} 个素材因 macOS 权限限制无法复制。\n\n"
                        + "\n".join(summary_lines)
                        + "\n\n请打开「系统设置 > 隐私与安全性 > 文件与文件夹」或"
                        "「完全磁盘访问权限」，允许 Premiere Packager 访问外置卷/网络卷后重试。"
                    ),
                    parent=self.master,
                )
                return f"打包失败：{permission_errors} 项权限不足"

            if error_count > 0 or project_errors > 0:
                self.update_progress_display(100.0, f"打包结束（{error_count + project_errors} 项失败）")
                error_preview_lines: list[str] = []
                for err in (data.get("errors") or [])[:5]:
                    error_preview_lines.append(f"• {err.get('name')}：{err.get('error')}")
                if project_errors > 0:
                    error_preview_lines.append(
                        f"• 工程副本 ({project_file.get('name', '')})：{project_file.get('error', '复制失败')}"
                    )
                if error_count > 5:
                    error_preview_lines.append(f"… 其余 {error_count - 5} 项请查看报告文件。")
                self.log("失败详情：\n" + "\n".join(error_preview_lines))
                messagebox.showwarning(
                    "打包未完全成功",
                    (
                        "部分文件复制失败，请核对以下信息：\n\n"
                        + "\n".join(summary_lines)
                        + "\n\n失败原因摘要：\n"
                        + "\n".join(error_preview_lines)
                    ),
                    parent=self.master,
                )
                return f"打包未完全成功（{error_count + project_errors} 项失败）"

            self.update_progress_display(100.0, "打包完成 100.0%")
            messagebox.showinfo("打包完成", "素材打包已完成。\n\n" + "\n".join(summary_lines), parent=self.master)
            return "打包完成"

        if event_type == "copy_cancelled":
            totals = data["totals"]
            self.log(
                f"已停止打包：已复制 {totals.get('copied', 0)} 条，跳过 {totals.get('skipped', 0)} 条，"
                f"失败 {totals.get('errors', 0)} 条；报告：{data['reportPath']}"
            )
            messagebox.showinfo(
                "已停止打包",
                (
                    "素材打包已停止（未完成的临时文件已清理，原有文件不受影响）。\n\n"
                    f"已复制：{totals.get('copied', 0)} 条，跳过：{totals.get('skipped', 0)} 条，失败：{totals.get('errors', 0)} 条\n"
                    f"报告：{data['reportPath']}"
                ),
                parent=self.master,
            )
            return "已停止打包"

        self.log(json.dumps(data, ensure_ascii=False, indent=2))
        self.reset_progress_display()
        return "执行完成"

    def _load_sequences_task(self, project_path: str) -> dict:
        sequences = list_sequences(project_path)
        return {"event": "sequences", "data": sequences}

    def _scan_media_task(self, project_path: str, sequence_uid: str, include_nested: bool) -> dict:
        def _on_progress(progress_payload: dict) -> None:
            self.event_queue.put(("progress", progress_payload))

        manifest = scan_sequence_media(
            project_path,
            sequence_uid,
            include_nested=include_nested,
            on_progress=_on_progress,
        )
        return {"event": "manifest", "data": manifest}

    def _copy_media_task(
        self,
        manifest_snapshot: dict,
        destination: str,
        preserve_structure: bool,
        overwrite: bool,
        conflict_resolution: str,
    ) -> dict:
        def _on_progress(progress_payload: dict) -> None:
            self.event_queue.put(("progress", progress_payload))

        report = execute_copy_package(
            manifest_snapshot,
            destination,
            preserve_structure=preserve_structure,
            overwrite=overwrite,
            conflict_resolution=conflict_resolution,
            check_space=True,
            run_preflight=True,
            cancel_event=self.copy_cancel_event,
            on_progress=_on_progress,
            active_partials=self._active_partials,
            active_partials_lock=self._active_partials_lock,
        )
        if report.get("cancelled"):
            return {"event": "copy_cancelled", "data": report}
        return {"event": "copy", "data": report}


def launch() -> None:
    if sys.platform == "darwin" and getattr(tk, "TkVersion", 0) < 8.6:
        print(
            f"当前 Python 使用的 Tk 版本过旧（Tk {getattr(tk, 'TkVersion', '?')}），"
            "请改用 PRProjTool.command 或带 Tk >= 8.6 的 Python 运行。",
            file=sys.stderr,
        )
        sys.exit(1)
    root = tk.Tk()
    PRProjPackagerApp(root)
    root.mainloop()


if __name__ == "__main__":
    launch()
