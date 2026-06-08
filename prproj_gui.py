from __future__ import annotations

import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path
import tkinter as tk
import tkinter.font as tkfont
from tkinter import filedialog, messagebox, ttk
from tkinter.scrolledtext import ScrolledText
from urllib.parse import unquote, urlparse

try:
    from tkinterdnd2 import COPY as DND_COPY
    from tkinterdnd2 import DND_FILES, TkinterDnD
except ImportError:
    _LOCAL_DND_ROOT = Path(__file__).resolve().parent
    if (_LOCAL_DND_ROOT / "tkinterdnd2").exists():
        sys.path.insert(0, str(_LOCAL_DND_ROOT))
        try:
            from tkinterdnd2 import COPY as DND_COPY
            from tkinterdnd2 import DND_FILES, TkinterDnD
        except ImportError:
            DND_COPY = None
            DND_FILES = None
            TkinterDnD = None
    else:
        DND_COPY = None
        DND_FILES = None
        TkinterDnD = None


PROJECT_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
CORE_SCRIPT = PROJECT_DIR / "prproj_tool_core.js"
PACKAGED_MEDIA_DIR_NAME = "Media"
PACKAGED_PROJECT_DIR_NAME = "Project"


def read_app_version() -> str:
    package_path = PROJECT_DIR / "package.json"
    if package_path.exists():
        try:
            return json.loads(package_path.read_text(encoding="utf8")).get("version") or "1.1.2"
        except (OSError, json.JSONDecodeError):
            pass
    return "1.1.2"


APP_VERSION = read_app_version()
WINDOW_TITLE = f"Premiere Project Packager v{APP_VERSION}"
_DROP_SPLITTER = tk.Tcl()


def resolve_node_binary() -> str:
    bundled_node = PROJECT_DIR / "node"
    if bundled_node.exists():
        return str(bundled_node)
    for candidate in ("/usr/local/bin/node", "/opt/homebrew/bin/node", "/usr/bin/node"):
        if Path(candidate).exists():
            return candidate
    return shutil.which("node") or "node"


class CoreCommandError(RuntimeError):
    pass


class CopyCancelledError(RuntimeError):
    pass


def run_core_command(command: str, **options) -> dict:
    argv = [resolve_node_binary(), str(CORE_SCRIPT), command]
    for key, value in options.items():
        if value is None:
            continue
        flag = f"--{key.replace('_', '-')}"
        if isinstance(value, bool):
            argv.extend([flag, "true" if value else "false"])
            continue
        argv.extend([flag, str(value)])

    completed = subprocess.run(
        argv,
        cwd=str(PROJECT_DIR),
        capture_output=True,
        text=True,
        check=False,
    )
    stdout = completed.stdout.strip()
    if not stdout:
        raise CoreCommandError(completed.stderr.strip() or "命令没有返回结果。")
    try:
        payload = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise CoreCommandError(f"无法解析命令输出: {stdout}") from exc
    if not payload.get("ok"):
        raise CoreCommandError(payload.get("error") or "执行失败")
    return payload


def is_permission_error_message(message: object) -> bool:
    text = str(message).lower()
    return "operation not permitted" in text or "permission denied" in text


def manifest_status(item: dict) -> str:
    if item.get("missing"):
        return "missing"
    if item.get("filteredRename"):
        return "filtered_rename"
    if item.get("selected"):
        return "selected"
    return "normal"


def normalize_size_bytes(value: object) -> int:
    if value in (None, "", False):
        return 0
    try:
        numeric = int(value)
    except (TypeError, ValueError):
        return 0
    return max(numeric, 0)


def format_bytes(size_bytes: object) -> str:
    size = float(normalize_size_bytes(size_bytes))
    if size <= 0:
        return "0 B"
    units = ["B", "KB", "MB", "GB", "TB", "PB"]
    unit_index = 0
    while size >= 1024 and unit_index < len(units) - 1:
        size /= 1024
        unit_index += 1
    precision = 0 if unit_index == 0 else 2
    return f"{size:.{precision}f} {units[unit_index]}"


def path_contains_filter_keyword(file_path: str, keyword: str) -> bool:
    normalized_keyword = keyword.strip().lower()
    if not normalized_keyword:
        return False
    return normalized_keyword in file_path.replace("\\", "/").lower()


def destination_path_for_source(destination_root: str, source_path: str, preserve_structure: bool) -> str:
    if preserve_structure:
        relative_path = source_path.lstrip("/\\")
        normalized_relative = relative_path.replace("\\", os.sep).replace("/", os.sep)
        return os.path.join(destination_root, normalized_relative)
    return os.path.join(destination_root, os.path.basename(source_path))


def normalize_dropped_path(raw_path: str) -> str:
    value = raw_path.strip()
    if not value:
        return ""
    if value.startswith("file://"):
        parsed = urlparse(value)
        path = unquote(parsed.path)
        if parsed.netloc and parsed.netloc != "localhost":
            path = f"//{parsed.netloc}{path}"
        if len(path) >= 3 and path[0] == "/" and path[2] == ":":
            path = path[1:]
        value = path
    return value


def parse_drop_file_list(raw_data: str) -> tuple[str, ...]:
    if not raw_data.strip():
        return ()
    try:
        items = _DROP_SPLITTER.splitlist(raw_data)
    except tk.TclError:
        items = (raw_data,)
    normalized = []
    for item in items:
        path = normalize_dropped_path(item)
        if path:
            normalized.append(path)
    return tuple(normalized)


class PRProjPackagerApp(ttk.Frame):
    def __init__(self, master: tk.Tk) -> None:
        super().__init__(master, padding=16)
        self.master.title(WINDOW_TITLE)
        self.master.geometry("1280x1000")
        self.master.minsize(1080, 900)

        self.project_path = tk.StringVar()
        self.sequence_label = tk.StringVar()
        self.sequence_uid = tk.StringVar()
        self.include_nested = tk.BooleanVar(value=True)
        self.destination_dir = tk.StringVar()
        self.preserve_structure = tk.BooleanVar(value=False)
        self.overwrite = tk.BooleanVar(value=False)
        self.exclude_keyword = tk.StringVar(value="Rename")
        self.status_var = tk.StringVar(value="就绪")
        self.sequence_summary = tk.StringVar(value="尚未读取序列")
        self.manifest_summary = tk.StringVar(value="尚未生成素材清单")
        self.progress_text = tk.StringVar(value="")
        self.copy_progress_summary = tk.StringVar(value="打包进度 0.0%")

        self.sequences: list[dict] = []
        self.sequence_labels: list[str] = []
        self.manifest_items: list[dict] = []
        self.event_queue: queue.Queue[tuple[str, object]] = queue.Queue()
        self.worker_thread: threading.Thread | None = None
        self.active_task_kind: str | None = None
        self.copy_cancel_event = threading.Event()
        self.progress_value = tk.DoubleVar(value=0.0)
        self.copy_button: ttk.Button | None = None
        self.package_progress: ttk.Progressbar | None = None
        self.project_entry: ttk.Entry | None = None
        self.destination_entry: ttk.Entry | None = None
        self.keyword_chip_frame: ttk.Frame | None = None
        self.log_box: ttk.LabelFrame | None = None
        self.log_toggle_button: ttk.Button | None = None
        self.log_visible = False
        self._last_drop_signature: tuple[str, float] = ("", 0.0)
        self.exclude_keywords: list[str] = []

        self.pack(fill="both", expand=True)
        self._configure_style()
        self._build_ui()
        self._setup_drop_targets()
        self.after(120, self._poll_queue)

    def _configure_style(self) -> None:
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        self.master.configure(bg="#f4efe8")
        style.configure(".", background="#f4efe8", foreground="#2d241f", font=("PingFang SC", 12))
        style.configure("App.TFrame", background="#f4efe8")
        style.configure("App.TLabelframe", background="#fbf8f4", padding=14, borderwidth=1, relief="solid")
        style.configure("App.TLabelframe.Label", background="#fbf8f4", foreground="#3a2c23", font=("PingFang SC", 12, "bold"))
        style.configure("Title.TLabel", background="#f4efe8", foreground="#2b211b", font=("PingFang SC", 20, "bold"))
        style.configure("Subtitle.TLabel", background="#f4efe8", foreground="#6f6258", font=("PingFang SC", 11))
        style.configure("SectionTitle.TLabel", background="#fbf8f4", foreground="#332821", font=("PingFang SC", 13, "bold"))
        style.configure("Primary.TButton", padding=(16, 9), font=("PingFang SC", 12, "bold"))
        style.map("Primary.TButton", background=[("active", "#d7b893"), ("!disabled", "#e4c9a6")])
        style.configure("Status.TLabel", background="#f4efe8", foreground="#54463d", font=("PingFang SC", 11))
        style.configure("Hint.TLabel", background="#fbf8f4", foreground="#6b625b", font=("PingFang SC", 10))
        style.configure("Summary.TLabel", background="#eee8df", foreground="#2f3f34", font=("PingFang SC", 12, "bold"), padding=(10, 7))
        style.configure("FooterHint.TLabel", background="#f4efe8", foreground="#6b625b", font=("PingFang SC", 10))
        style.configure("App.TEntry", fieldbackground="#fffdfa", padding=6)
        style.configure("App.TCombobox", padding=4)

    def _build_ui(self) -> None:
        header = ttk.Frame(self, style="App.TFrame")
        header.pack(fill="x", expand=False, pady=(0, 12))
        ttk.Label(header, text=WINDOW_TITLE, style="Title.TLabel").pack(anchor="w")
        ttk.Label(
            header,
            text="读取 Premiere 工程里的序列，生成该序列的素材清单，筛选后再执行打包复制。",
            style="Subtitle.TLabel",
        ).pack(anchor="w", pady=(4, 0))

        project_box = ttk.LabelFrame(self, text="工程文件", style="App.TLabelframe")
        project_box.pack(fill="x", expand=False)
        project_row = ttk.Frame(project_box)
        project_row.pack(fill="x", expand=True)
        self.project_entry = ttk.Entry(project_row, textvariable=self.project_path, style="App.TEntry")
        self.project_entry.pack(side="left", fill="x", expand=True)
        ttk.Button(project_row, text="选择工程", command=self.choose_project).pack(side="left", padx=(10, 0))
        ttk.Label(project_box, textvariable=self.sequence_summary, style="Hint.TLabel").pack(anchor="w", pady=(8, 0))

        controls = ttk.Frame(self, style="App.TFrame")
        controls.pack(fill="x", expand=False, pady=(14, 0))
        controls.columnconfigure(0, weight=1)
        controls.columnconfigure(1, weight=1)

        sequence_box = ttk.LabelFrame(controls, text="序列与清单", style="App.TLabelframe")
        sequence_box.grid(row=0, column=0, sticky="nsew", padx=(0, 8))
        self._build_sequence_box(sequence_box)

        package_box = ttk.LabelFrame(controls, text="打包输出", style="App.TLabelframe")
        package_box.grid(row=0, column=1, sticky="nsew", padx=(8, 0))
        self._build_package_box(package_box)

        footer = ttk.Frame(self, padding=(0, 12, 0, 0))
        footer.pack(side="bottom", fill="x", expand=False)

        status_row = ttk.Frame(footer)
        status_row.pack(fill="x", expand=False)
        ttk.Label(status_row, text="状态:", style="Status.TLabel").pack(side="left")
        ttk.Label(status_row, textvariable=self.status_var, style="Status.TLabel").pack(side="left", padx=(8, 0))
        ttk.Label(status_row, textvariable=self.progress_text, style="Status.TLabel").pack(side="right")

        self.log_toggle_button = ttk.Button(footer, text="显示执行日志", command=self.toggle_log_output)
        self.log_toggle_button.pack(anchor="w", pady=(8, 0))

        self.log_box = ttk.LabelFrame(footer, text="执行日志", style="App.TLabelframe")
        self.log_output = ScrolledText(self.log_box, height=4, wrap="word", font=("Menlo", 11))
        self.log_output.pack(fill="both", expand=True)
        ttk.Label(
            footer,
            text="清单扫描和打包不会在 /private/tmp 长期保留缓存；复制过程直接执行，并在目标目录写出报告。",
            style="FooterHint.TLabel",
        ).pack(anchor="w", pady=(8, 0))

        manifest_box = ttk.LabelFrame(self, text="素材清单", style="App.TLabelframe")
        manifest_box.pack(side="top", fill="both", expand=True, pady=(14, 0))
        self._build_manifest_box(manifest_box)

    def _build_sequence_box(self, parent: ttk.Frame) -> None:
        ttk.Label(parent, text="先指定一个序列，再生成素材清单", style="SectionTitle.TLabel").pack(anchor="w", pady=(0, 10))
        form = ttk.Frame(parent)
        form.pack(fill="x", expand=False)
        form.columnconfigure(1, weight=1)

        ttk.Label(form, text="目标序列").grid(row=0, column=0, sticky="w", pady=(0, 10))
        self.sequence_combo = ttk.Combobox(
            form,
            textvariable=self.sequence_label,
            state="readonly",
            values=[],
            style="App.TCombobox",
        )
        self.sequence_combo.grid(row=0, column=1, sticky="ew", pady=(0, 10))
        self.sequence_combo.bind("<<ComboboxSelected>>", self._on_sequence_selected)

        ttk.Checkbutton(form, text="递归包含嵌套序列底层素材", variable=self.include_nested).grid(
            row=1, column=1, sticky="w", pady=(0, 10)
        )
        ttk.Button(parent, text="生成素材清单", style="Primary.TButton", command=self.scan_media).pack(anchor="e", pady=(6, 0))

    def _build_package_box(self, parent: ttk.Frame) -> None:
        ttk.Label(parent, text="筛好清单后，再执行复制打包", style="SectionTitle.TLabel").pack(anchor="w", pady=(0, 10))
        form = ttk.Frame(parent)
        form.pack(fill="x", expand=False)
        form.columnconfigure(1, weight=1)

        ttk.Label(form, text="目标文件夹").grid(row=0, column=0, sticky="w", pady=(0, 10))
        target_row = ttk.Frame(form)
        target_row.grid(row=0, column=1, sticky="ew", pady=(0, 10))
        target_row.columnconfigure(0, weight=1)
        self.destination_entry = ttk.Entry(target_row, textvariable=self.destination_dir, style="App.TEntry")
        self.destination_entry.grid(row=0, column=0, sticky="ew")
        ttk.Button(target_row, text="选择", command=self.choose_destination).grid(row=0, column=1, padx=(10, 0))

        ttk.Checkbutton(form, text="保留原目录结构", variable=self.preserve_structure).grid(row=1, column=1, sticky="w")
        ttk.Checkbutton(form, text="覆盖已有文件", variable=self.overwrite).grid(row=2, column=1, sticky="w", pady=(8, 0))
        ttk.Label(
            form,
            text="打包后将自动创建 Media/ 素材文件夹和 Project/ 工程文件夹",
            style="Hint.TLabel",
        ).grid(row=3, column=1, sticky="w", pady=(8, 0))

        progress_box = ttk.Frame(parent)
        progress_box.pack(fill="x", expand=False, pady=(14, 0))
        progress_box.columnconfigure(0, weight=1)
        self.package_progress = ttk.Progressbar(progress_box, mode="determinate", variable=self.progress_value, maximum=100)
        self.package_progress.grid(row=0, column=0, sticky="ew", padx=(0, 12))
        ttk.Label(progress_box, textvariable=self.copy_progress_summary, style="Status.TLabel").grid(row=0, column=1, sticky="e")

        button_row = ttk.Frame(parent)
        button_row.pack(fill="x", expand=False, pady=(10, 0))
        self.copy_button = ttk.Button(button_row, text="开始打包", style="Primary.TButton", command=self.on_copy_button)
        self.copy_button.pack(anchor="e")

    def _build_manifest_box(self, parent: ttk.Frame) -> None:
        toolbar = ttk.Frame(parent)
        toolbar.pack(fill="x", expand=False, pady=(0, 10))
        toolbar.columnconfigure(3, weight=1)
        ttk.Label(toolbar, text="筛选关键字").grid(row=0, column=0, sticky="w")
        ttk.Entry(toolbar, textvariable=self.exclude_keyword, style="App.TEntry", width=16).grid(row=0, column=1, sticky="w", padx=(8, 6))
        ttk.Button(toolbar, text="添加筛选", command=self.add_exclude_keyword).grid(row=0, column=2, padx=(0, 10))
        self.keyword_chip_frame = ttk.Frame(toolbar)
        self.keyword_chip_frame.grid(row=0, column=3, sticky="w")
        self._refresh_keyword_chips()

        ttk.Label(parent, textvariable=self.manifest_summary, style="Summary.TLabel").pack(fill="x", expand=False, pady=(0, 10))

        columns = ("selected", "name", "path")
        tree_wrap = ttk.Frame(parent)
        tree_wrap.pack(fill="both", expand=True)
        tree_wrap.columnconfigure(0, weight=1)
        tree_wrap.rowconfigure(0, weight=1)

        self.manifest_tree = ttk.Treeview(tree_wrap, columns=columns, show="headings", height=12)
        self.manifest_tree.heading("selected", text="勾选")
        self.manifest_tree.heading("name", text="文件名")
        self.manifest_tree.heading("path", text="完整路径")
        self.manifest_tree.column("selected", width=70, anchor="center", stretch=False)
        self.manifest_tree.column("name", width=260, anchor="w", stretch=False)
        self.manifest_tree.column("path", width=1800, minwidth=900, anchor="w", stretch=False)
        y_scrollbar = ttk.Scrollbar(tree_wrap, orient="vertical", command=self.manifest_tree.yview)
        x_scrollbar = ttk.Scrollbar(tree_wrap, orient="horizontal", command=self.manifest_tree.xview)
        self.manifest_tree.configure(yscrollcommand=y_scrollbar.set, xscrollcommand=x_scrollbar.set)
        self.manifest_tree.grid(row=0, column=0, sticky="nsew")
        y_scrollbar.grid(row=0, column=1, sticky="ns")
        x_scrollbar.grid(row=1, column=0, sticky="ew")
        self.manifest_tree.tag_configure("missing", foreground="#a74b4b")
        self.manifest_tree.tag_configure("filtered_rename", foreground="#807168")
        self.manifest_tree.tag_configure("selected", foreground="#24412f")
        self.manifest_tree.bind("<Button-1>", self._on_manifest_click)
        self.manifest_tree.bind("<space>", self._toggle_selected_row)

    def log(self, message: str) -> None:
        self.log_output.insert("end", f"{message}\n")
        self.log_output.see("end")

    def toggle_log_output(self) -> None:
        if self.log_box is None or self.log_toggle_button is None:
            return
        self.log_visible = not self.log_visible
        if self.log_visible:
            self.log_box.pack(fill="x", expand=False, pady=(8, 0), before=self.log_toggle_button.master.winfo_children()[-1])
            self.log_toggle_button.configure(text="隐藏执行日志")
            return
        self.log_box.pack_forget()
        self.log_toggle_button.configure(text="显示执行日志")

    def set_busy(self, busy: bool, status: str, *, determinate: bool = False) -> None:
        self.status_var.set(status)
        if self.package_progress is None:
            return
        if busy:
            self.package_progress.configure(mode="determinate" if determinate else "indeterminate")
            if determinate:
                self.package_progress.stop()
            else:
                self.progress_value.set(0.0)
                self.progress_text.set("")
                self.package_progress.start(10)
        else:
            self.package_progress.stop()
            self.package_progress.configure(mode="determinate")

    def reset_progress_display(self) -> None:
        self.progress_value.set(0.0)
        self.progress_text.set("")
        self.copy_progress_summary.set("打包进度 0.0%")

    def update_progress_display(self, percent: float, message: str = "") -> None:
        bounded = max(0.0, min(percent, 100.0))
        self.progress_value.set(bounded)
        self.progress_text.set(f"{bounded:.1f}%")
        self.copy_progress_summary.set(message or f"打包进度 {bounded:.1f}%")
        if message:
            self.status_var.set(message)

    def set_copy_button_state(self, mode: str) -> None:
        if not self.copy_button:
            return
        if mode == "copying":
            self.copy_button.configure(text="停止打包", command=self.on_copy_button, state="normal")
            return
        if mode == "stopping":
            self.copy_button.configure(text="正在停止...", command=self.on_copy_button, state="disabled")
            return
        self.copy_button.configure(text="开始打包", command=self.on_copy_button, state="normal")

    def choose_project(self) -> None:
        selected = filedialog.askopenfilename(
            title="选择 Premiere 工程",
            filetypes=[("Premiere Project", "*.prproj"), ("All Files", "*.*")],
        )
        if not selected:
            return
        self.project_path.set(selected)
        self.clear_manifest()
        self.log(f"已选择工程: {selected}")
        self.load_sequences()

    def choose_destination(self) -> None:
        selected = filedialog.askdirectory(title="选择素材输出目录")
        if selected:
            self.destination_dir.set(selected)

    def _setup_drop_targets(self) -> None:
        if not DND_FILES or not hasattr(self.master, "drop_target_register"):
            return
        if self.project_entry is not None:
            self.project_entry.drop_target_register(DND_FILES)
            self.project_entry.dnd_bind("<<Drop>>", self.on_drop_project)
        if self.destination_entry is not None:
            self.destination_entry.drop_target_register(DND_FILES)
            self.destination_entry.dnd_bind("<<Drop>>", self.on_drop_destination)

    def _dedupe_drop_event(self, raw_data: str) -> bool:
        now = time.monotonic()
        if raw_data == self._last_drop_signature[0] and now - self._last_drop_signature[1] < 0.5:
            return True
        self._last_drop_signature = (raw_data, now)
        return False

    def on_drop_project(self, event) -> str | None:
        raw_data = getattr(event, "data", "")
        if self._dedupe_drop_event(raw_data):
            return DND_COPY
        raw_paths = parse_drop_file_list(raw_data)
        project_paths = [path for path in raw_paths if Path(path).suffix.lower() == ".prproj"]
        if not project_paths:
            self.log("已忽略拖入内容：工程文件框只接受 .prproj 文件。")
            return DND_COPY
        selected = project_paths[0]
        self.project_path.set(selected)
        self.clear_manifest()
        self.log(f"已拖入工程: {selected}")
        if len(project_paths) > 1:
            self.log(f"本次拖放包含多个工程，已取第一个，共忽略 {len(project_paths) - 1} 个。")
        self.load_sequences()
        return DND_COPY

    def on_drop_destination(self, event) -> str | None:
        raw_data = getattr(event, "data", "")
        if self._dedupe_drop_event(raw_data):
            return DND_COPY
        raw_paths = parse_drop_file_list(raw_data)
        directories = [path for path in raw_paths if os.path.isdir(path)]
        if not directories:
            self.log("已忽略拖入内容：目标文件夹框只接受文件夹。")
            return DND_COPY
        selected = directories[0]
        self.destination_dir.set(selected)
        self.log(f"已拖入目标文件夹: {selected}")
        if len(directories) > 1:
            self.log(f"本次拖放包含多个文件夹，已取第一个，共忽略 {len(directories) - 1} 个。")
        return DND_COPY

    def clear_manifest(self) -> None:
        self.manifest_items = []
        self.exclude_keywords = []
        self._refresh_keyword_chips()
        self.refresh_manifest_tree()

    def _build_sequence_labels(self, sequences: list[dict]) -> list[str]:
        name_counts: dict[str, int] = {}
        exact_names = {item["name"] for item in sequences}
        for item in sequences:
            name_counts[item["name"]] = name_counts.get(item["name"], 0) + 1
        labels = []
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

    def _build_sequence_summary(self, sequences: list[dict]) -> str:
        if not sequences:
            return "尚未读取序列"
        return f"已读取 {len(sequences)} 条序列，请选择一个序列生成素材清单。"

    def _on_sequence_selected(self, _event=None) -> None:
        index = self.sequence_combo.current()
        if 0 <= index < len(self.sequences):
            self.sequence_uid.set(self.sequences[index]["uid"])
        self.clear_manifest()

    def _visible_manifest_items(self) -> list[dict]:
        items = list(self.manifest_items)
        if self.exclude_keywords:
            return [item for item in items if not item.get("filteredRename") and not item.get("missing")]
        return items

    def _refresh_keyword_chips(self) -> None:
        if self.keyword_chip_frame is None:
            return
        for child in self.keyword_chip_frame.winfo_children():
            child.destroy()
        if not self.exclude_keywords:
            ttk.Label(self.keyword_chip_frame, text="未添加筛选", style="Hint.TLabel").pack(side="left")
            return
        for keyword in self.exclude_keywords:
            ttk.Button(
                self.keyword_chip_frame,
                text=f"{keyword} ×",
                command=lambda value=keyword: self.remove_exclude_keyword(value),
            ).pack(side="left", padx=(0, 6))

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

    def _apply_exclude_keywords(self) -> None:
        for item in self.manifest_items:
            self._recalculate_item_state(item)
        self.refresh_manifest_tree()

    def _fit_manifest_columns(self, visible_items: list[dict]) -> None:
        if not visible_items:
            self.manifest_tree.column("path", width=1200, minwidth=900, stretch=False)
            return
        font = tkfont.nametofont("TkDefaultFont")
        longest_path = max((item.get("path", "") for item in visible_items), key=len, default="")
        measured_width = font.measure(longest_path) + 80
        self.manifest_tree.column("path", width=max(1200, min(measured_width, 7000)), minwidth=900, stretch=False)

    def refresh_manifest_tree(self) -> None:
        for row_id in self.manifest_tree.get_children():
            self.manifest_tree.delete(row_id)
        visible_items = self._visible_manifest_items()
        self._fit_manifest_columns(visible_items)
        for item in visible_items:
            status = manifest_status(item)
            item["status"] = status
            check_text = "--" if item.get("missing") else "[x]" if item.get("selected") else "[ ]"
            self.manifest_tree.insert(
                "",
                "end",
                iid=item["id"],
                values=(check_text, item.get("name", ""), item.get("path", "")),
                tags=(status,),
            )
        selected_count = sum(1 for item in self.manifest_items if item.get("selected"))
        missing_count = sum(1 for item in self.manifest_items if item.get("missing"))
        filtered_count = sum(1 for item in self.manifest_items if item.get("filteredRename"))
        total_size = sum(normalize_size_bytes(item.get("sizeBytes")) for item in self.manifest_items)
        selected_size = sum(normalize_size_bytes(item.get("sizeBytes")) for item in self.manifest_items if item.get("selected"))
        visible_size = sum(normalize_size_bytes(item.get("sizeBytes")) for item in visible_items)
        if self.exclude_keywords:
            leading_summary = f"素材清单: {len(visible_items)} 条, {format_bytes(visible_size)}"
        else:
            leading_summary = f"素材清单: {len(self.manifest_items)} 条, {format_bytes(total_size)}"
        summary_parts = [
            leading_summary,
            f"可复制: {selected_count} 条, {format_bytes(selected_size)}",
            f"离线 {missing_count} 条",
            f"已筛掉 {filtered_count} 条",
        ]
        if self.exclude_keywords:
            summary_parts.append(f"筛选词：{'、'.join(self.exclude_keywords)}")
        self.manifest_summary.set("；".join(summary_parts) + "。")

    def _toggle_item_selection(self, row_id: str) -> None:
        for item in self.manifest_items:
            if item["id"] != row_id or item.get("missing"):
                continue
            item["baseSelected"] = not bool(item.get("baseSelected"))
            self._recalculate_item_state(item)
            break

    def _on_manifest_click(self, event) -> str | None:
        if self.manifest_tree.identify_region(event.x, event.y) != "cell":
            return None
        row_id = self.manifest_tree.identify_row(event.y)
        column_id = self.manifest_tree.identify_column(event.x)
        if row_id and column_id == "#1":
            self._toggle_item_selection(row_id)
            self.refresh_manifest_tree()
            return "break"
        return None

    def _toggle_selected_row(self, _event=None) -> None:
        selected_rows = self.manifest_tree.selection() or ((self.manifest_tree.focus(),) if self.manifest_tree.focus() else ())
        if not selected_rows:
            return
        for row_id in selected_rows:
            self._toggle_item_selection(row_id)
        self.refresh_manifest_tree()

    def select_all_visible(self) -> None:
        for item in self._visible_manifest_items():
            if item.get("missing"):
                continue
            item["baseSelected"] = True
            self._recalculate_item_state(item)
        self.refresh_manifest_tree()

    def select_none_visible(self) -> None:
        for item in self._visible_manifest_items():
            if item.get("missing"):
                continue
            item["baseSelected"] = False
            self._recalculate_item_state(item)
        self.refresh_manifest_tree()

    def invert_visible(self) -> None:
        for item in self._visible_manifest_items():
            if item.get("missing"):
                continue
            item["baseSelected"] = not bool(item.get("baseSelected"))
            self._recalculate_item_state(item)
        self.refresh_manifest_tree()

    def add_exclude_keyword(self) -> None:
        keyword = self.exclude_keyword.get().strip()
        if not keyword:
            messagebox.showinfo("提示", "请先输入要去除的关键字。", parent=self.master)
            return
        lower_keywords = {value.lower() for value in self.exclude_keywords}
        if keyword.lower() in lower_keywords:
            self.log(f"筛选词“{keyword}”已存在。")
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
        kept_items = self._visible_manifest_items() if self.exclude_keywords else self.manifest_items
        kept_size = sum(normalize_size_bytes(item.get("sizeBytes")) for item in kept_items)
        self.log(
            f"已添加筛选词“{keyword}”，本次新筛掉 {changed} 条；当前显示 {len(kept_items)} 条，合计 {format_bytes(kept_size)}。"
        )

    def remove_exclude_keyword(self, keyword: str) -> None:
        self.exclude_keywords = [value for value in self.exclude_keywords if value != keyword]
        self._refresh_keyword_chips()
        self._apply_exclude_keywords()
        visible_items = self._visible_manifest_items()
        visible_size = sum(normalize_size_bytes(item.get("sizeBytes")) for item in visible_items)
        self.log(f"已删除筛选词“{keyword}”；当前显示 {len(visible_items)} 条，合计 {format_bytes(visible_size)}。")

    def load_sequences(self) -> None:
        project_path = self.project_path.get().strip()
        if not project_path:
            messagebox.showinfo("提示", "请先选择工程文件。", parent=self.master)
            return
        self._run_in_thread("正在读取序列…", self._load_sequences_task, project_path)

    def scan_media(self) -> None:
        project_path = self.project_path.get().strip()
        if not project_path:
            messagebox.showinfo("提示", "请先选择工程文件。", parent=self.master)
            return
        if not self.sequence_uid.get().strip():
            messagebox.showinfo("提示", "请先选择序列。", parent=self.master)
            return
        self._run_in_thread(
            "正在生成素材清单…",
            self._scan_media_task,
            project_path,
            self.sequence_uid.get().strip(),
        )

    def on_copy_button(self) -> None:
        if self.active_task_kind == "copy" and self.worker_thread and self.worker_thread.is_alive():
            self.request_stop_copy()
            return
        self.copy_selected_media()

    def copy_selected_media(self) -> None:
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
        if not any(item.get("selected") for item in self.manifest_items):
            messagebox.showinfo("提示", "当前没有勾选可打包的素材。", parent=self.master)
            return
        permission_failure = self._preflight_selected_media_access()
        if permission_failure:
            source_path, error = permission_failure
            messagebox.showerror(
                "没有素材盘访问权限",
                (
                    "应用无法读取素材盘中的文件，打包尚未开始。\n\n"
                    f"素材: {source_path}\n错误: {error}\n\n"
                    "请打开‘系统设置 > 隐私与安全性 > 文件与文件夹’或"
                    "‘完全磁盘访问权限’，允许 Premiere Project Packager "
                    "访问可移动卷，然后重新启动应用。"
                ),
                parent=self.master,
            )
            return
        self.copy_cancel_event = threading.Event()
        self.reset_progress_display()
        self.set_copy_button_state("copying")
        self._run_in_thread("正在打包素材… 0.0%", self._copy_media_task, project_path, destination, task_kind="copy", determinate=True)

    def _preflight_selected_media_access(self) -> tuple[str, str] | None:
        for item in self.manifest_items:
            source_path = item.get("path", "")
            if not item.get("selected") or item.get("missing") or not source_path:
                continue
            try:
                with open(source_path, "rb") as source_handle:
                    source_handle.read(1)
            except OSError as exc:
                if isinstance(exc, PermissionError) or is_permission_error_message(exc):
                    return source_path, str(exc)
        return None

    def request_stop_copy(self) -> None:
        if self.active_task_kind != "copy" or not self.worker_thread or not self.worker_thread.is_alive():
            return
        self.copy_cancel_event.set()
        self.set_copy_button_state("stopping")
        self.status_var.set("正在停止打包…")
        self.log("收到停止打包请求，当前文件处理完毕后会尽快停止。")

    def _run_in_thread(self, busy_text: str, func, *args, task_kind: str = "generic", determinate: bool = False) -> None:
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
        except Exception as exc:  # noqa: BLE001
            self.event_queue.put(("error", {"message": str(exc), "traceback": traceback.format_exc()}))
            return
        self.event_queue.put(("success", result))

    def _poll_queue(self) -> None:
        try:
            while True:
                event, payload = self.event_queue.get_nowait()
                if event == "progress":
                    self.update_progress_display(payload.get("percent", 0.0), payload.get("message", ""))
                    continue
                if event == "error":
                    self.set_busy(False, "执行失败")
                    self.active_task_kind = None
                    self.set_copy_button_state("idle")
                    self.reset_progress_display()
                    self.log(payload["traceback"])
                    messagebox.showerror("执行失败", payload["message"], parent=self.master)
                else:
                    next_status = self._handle_success(payload)
                    self.set_busy(False, next_status)
                    self.active_task_kind = None
                    self.set_copy_button_state("idle")
        except queue.Empty:
            pass
        self.after(120, self._poll_queue)

    def _handle_success(self, payload: dict) -> str:
        event_type = payload.get("event")
        data = payload.get("data")
        if event_type == "sequences":
            self.sequences = data
            self.sequence_labels = self._build_sequence_labels(data)
            self.sequence_combo.configure(values=self.sequence_labels)
            self.sequence_summary.set(self._build_sequence_summary(data))
            self.clear_manifest()
            if data:
                self.sequence_combo.current(0)
                self.sequence_label.set(self.sequence_labels[0])
                self.sequence_uid.set(data[0]["uid"])
            self.log(f"已读取 {len(data)} 条序列。")
            self.reset_progress_display()
            return "已读取序列"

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
            self._apply_exclude_keywords()
            self.log(
                f"已生成清单: {data['sequenceName']}，素材清单 {data['totals']['discovered']} 条，可复制 {data['totals']['selected']} 条，离线 {data['totals']['missing']} 条。"
            )
            self.reset_progress_display()
            return "已生成素材清单"

        if event_type == "copy":
            self.update_progress_display(100.0, "打包完成 100.0%")
            self.log(json.dumps(data, ensure_ascii=False, indent=2))
            permission_errors = data["totals"].get("permissionErrors", 0)
            if permission_errors:
                messagebox.showerror(
                    "没有素材盘访问权限",
                    (
                        f"有 {permission_errors} 个素材因 macOS 权限限制无法复制。\n\n"
                        "请打开‘系统设置 > 隐私与安全性 > 文件与文件夹’或"
                        "‘完全磁盘访问权限’，允许 Premiere Project Packager "
                        "访问可移动卷，然后重新启动应用。\n\n"
                        f"报告: {data['reportPath']}"
                    ),
                    parent=self.master,
                )
                return "打包失败：没有素材盘访问权限"
            project_file = data.get("projectFile") or {}
            project_status = project_file.get("status", "unknown")
            completion_message = (
                "打包完成。\n\n"
                f"素材目录: {data['mediaDir']}\n"
                f"工程目录: {data['projectDir']}\n"
                f"工程副本状态: {project_status}\n"
                f"报告: {data['reportPath']}"
            )
            if data["totals"].get("projectErrors", 0):
                messagebox.showwarning("打包完成，但工程复制失败", completion_message, parent=self.master)
                return "打包完成，但工程复制失败"
            messagebox.showinfo("完成", completion_message, parent=self.master)
            return "打包完成"
        if event_type == "copy_cancelled":
            self.log(json.dumps(data, ensure_ascii=False, indent=2))
            messagebox.showinfo("已停止", f"素材打包已停止。\n报告: {data['reportPath']}", parent=self.master)
            return "已停止打包"
        self.log(json.dumps(data, ensure_ascii=False, indent=2))
        self.reset_progress_display()
        return "执行完成"

    def _load_sequences_task(self, project_path: str) -> dict:
        payload = run_core_command("list-sequences", project=project_path)
        return {"event": "sequences", "data": payload["sequences"]}

    def _scan_media_task(self, project_path: str, sequence_uid: str) -> dict:
        payload = run_core_command(
            "scan-media",
            project=project_path,
            sequence_uid=sequence_uid,
            include_nested=self.include_nested.get(),
        )
        return {"event": "manifest", "data": payload}

    def _build_manifest_payload(self) -> dict:
        sequence_name = next((item["name"] for item in self.sequences if item["uid"] == self.sequence_uid.get().strip()), "")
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
                    "selected": bool(item.get("selected")),
                    "status": status,
                }
            )
        return {
            "projectPath": self.project_path.get().strip(),
            "sequenceUid": self.sequence_uid.get().strip(),
            "sequenceName": sequence_name,
            "includeNested": self.include_nested.get(),
            "items": items,
        }

    def _emit_copy_progress(self, bytes_done: int, total_bytes: int, processed_items: int, total_items: int) -> None:
        if total_bytes > 0:
            percent = (bytes_done / total_bytes) * 100
        elif total_items > 0:
            percent = (processed_items / total_items) * 100
        else:
            percent = 100.0
        percent = max(0.0, min(percent, 100.0))
        message = (
            f"打包进度 {percent:.1f}%"
            f"  {processed_items}/{total_items} 条  {format_bytes(bytes_done)} / {format_bytes(total_bytes)}"
        )
        self.event_queue.put(
            (
                "progress",
                {
                    "percent": percent,
                    "message": message,
                },
            )
        )

    def _copy_file_with_progress(self, source_path: str, target_path: str, base_bytes_done: int, total_bytes: int, processed_items: int, total_items: int) -> int:
        file_size = normalize_size_bytes(os.path.getsize(source_path))
        temp_target_path = f"{target_path}.codex-partial"
        copied_for_file = 0
        last_emit = 0.0
        try:
            with open(source_path, "rb") as source_handle, open(temp_target_path, "wb") as target_handle:
                while True:
                    if self.copy_cancel_event.is_set():
                        raise CopyCancelledError("用户停止了打包任务。")
                    chunk = source_handle.read(8 * 1024 * 1024)
                    if not chunk:
                        break
                    target_handle.write(chunk)
                    copied_for_file += len(chunk)
                    now = time.monotonic()
                    if now - last_emit >= 0.12 or copied_for_file == file_size:
                        self._emit_copy_progress(
                            base_bytes_done + copied_for_file,
                            total_bytes,
                            processed_items,
                            total_items,
                        )
                        last_emit = now
            try:
                shutil.copystat(source_path, temp_target_path)
            except OSError:
                pass
            os.replace(temp_target_path, target_path)
        except Exception:
            if os.path.exists(temp_target_path):
                os.unlink(temp_target_path)
            raise
        return copied_for_file

    def _copy_project_file(self, project_path: str, destination: str, overwrite: bool) -> dict:
        project_dir = os.path.join(destination, PACKAGED_PROJECT_DIR_NAME)
        os.makedirs(project_dir, exist_ok=True)
        target_path = os.path.join(project_dir, os.path.basename(project_path))
        result = {
            "sourcePath": project_path,
            "targetPath": target_path,
            "name": os.path.basename(project_path),
            "sizeBytes": 0,
            "status": "pending",
        }
        if os.path.exists(project_path):
            result["sizeBytes"] = normalize_size_bytes(os.path.getsize(project_path))
        else:
            result["status"] = "missing"
            result["error"] = "工程文件不存在"
            return result
        if os.path.exists(target_path) and not overwrite:
            result["status"] = "skipped"
            result["reason"] = "exists"
            return result
        try:
            shutil.copy2(project_path, target_path)
            result["status"] = "copied"
        except OSError as exc:
            result["status"] = "error"
            result["error"] = str(exc)
        return result

    def _copy_media_task(self, project_path: str, destination: str) -> dict:
        manifest_payload = self._build_manifest_payload()
        preserve_structure = self.preserve_structure.get()
        overwrite = self.overwrite.get()

        os.makedirs(destination, exist_ok=True)
        media_destination = os.path.join(destination, PACKAGED_MEDIA_DIR_NAME)
        os.makedirs(media_destination, exist_ok=True)

        copied: list[dict] = []
        skipped: list[dict] = []
        missing: list[dict] = []
        filtered: list[dict] = []
        errors: list[dict] = []
        selected_items: list[dict] = []

        for raw_item in manifest_payload["items"]:
            item = {
                "id": raw_item.get("id", ""),
                "name": raw_item.get("name", "") or os.path.basename(raw_item.get("path", "")),
                "path": raw_item.get("path", ""),
                "sizeBytes": normalize_size_bytes(raw_item.get("sizeBytes")),
                "missing": bool(raw_item.get("missing")),
                "filteredRename": bool(raw_item.get("filteredRename")),
                "selected": bool(raw_item.get("selected")) and not bool(raw_item.get("missing")),
            }
            if item["filteredRename"]:
                filtered.append(
                    {
                        "sourcePath": item["path"],
                        "targetPath": destination_path_for_source(media_destination, item["path"], preserve_structure),
                        "name": item["name"],
                        "sizeBytes": item["sizeBytes"],
                        "reason": "rename_folder",
                    }
                )
                continue
            if item["missing"] or not item["path"] or not os.path.exists(item["path"]):
                missing.append(
                    {
                        "sourcePath": item["path"],
                        "targetPath": destination_path_for_source(media_destination, item["path"], preserve_structure),
                        "name": item["name"],
                        "sizeBytes": item["sizeBytes"],
                    }
                )
                continue
            if item["selected"]:
                selected_items.append(item)

        total_items = len(selected_items)
        total_bytes = sum(item["sizeBytes"] for item in selected_items)
        bytes_done = 0
        processed_items = 0
        self._emit_copy_progress(bytes_done, total_bytes, processed_items, total_items)

        cancelled = False
        cancel_reason = None

        for item in selected_items:
            source_path = item["path"]
            target_path = destination_path_for_source(media_destination, source_path, preserve_structure)
            size_bytes = item["sizeBytes"]

            if self.copy_cancel_event.is_set():
                cancelled = True
                cancel_reason = "用户停止了打包任务。"
                break

            os.makedirs(os.path.dirname(target_path), exist_ok=True)
            if os.path.exists(target_path) and not overwrite:
                skipped.append(
                    {
                        "sourcePath": source_path,
                        "targetPath": target_path,
                        "name": item["name"],
                        "sizeBytes": size_bytes,
                        "reason": "exists",
                    }
                )
                processed_items += 1
                bytes_done += size_bytes
                self._emit_copy_progress(bytes_done, total_bytes, processed_items, total_items)
                continue

            try:
                copied_bytes = self._copy_file_with_progress(
                    source_path,
                    target_path,
                    bytes_done,
                    total_bytes,
                    processed_items,
                    total_items,
                )
                copied.append(
                    {
                        "sourcePath": source_path,
                        "targetPath": target_path,
                        "name": item["name"],
                        "sizeBytes": size_bytes,
                    }
                )
                bytes_done += copied_bytes
                processed_items += 1
                self._emit_copy_progress(bytes_done, total_bytes, processed_items, total_items)
            except CopyCancelledError as exc:
                cancelled = True
                cancel_reason = str(exc)
                break
            except Exception as exc:  # noqa: BLE001
                errors.append(
                    {
                        "sourcePath": source_path,
                        "targetPath": target_path,
                        "name": item["name"],
                        "sizeBytes": size_bytes,
                        "error": str(exc),
                    }
                )
                if os.path.exists(target_path):
                    try:
                        os.unlink(target_path)
                    except OSError:
                        pass
                bytes_done += size_bytes
                processed_items += 1
                self._emit_copy_progress(bytes_done, total_bytes, processed_items, total_items)

        if not cancelled:
            self._emit_copy_progress(total_bytes, total_bytes, total_items, total_items)

        project_copy = None
        if not cancelled:
            project_copy = self._copy_project_file(project_path, destination, overwrite)

        report = {
            "projectPath": project_path,
            "sequenceUid": manifest_payload["sequenceUid"],
            "sequenceName": manifest_payload["sequenceName"],
            "includeNested": bool(manifest_payload["includeNested"]),
            "destinationDir": destination,
            "mediaDir": media_destination,
            "projectDir": os.path.join(destination, PACKAGED_PROJECT_DIR_NAME),
            "preserveStructure": preserve_structure,
            "overwrite": overwrite,
            "cancelled": cancelled,
            "cancelReason": cancel_reason,
            "totals": {
                "discovered": len(manifest_payload["items"]),
                "selected": len(selected_items),
                "copied": len(copied),
                "skipped": len(skipped),
                "missing": len(missing),
                "filtered": len(filtered),
                "errors": len(errors),
                "permissionErrors": sum(is_permission_error_message(item.get("error")) for item in errors),
                "projectCopied": 1 if project_copy and project_copy.get("status") == "copied" else 0,
                "projectSkipped": 1 if project_copy and project_copy.get("status") == "skipped" else 0,
                "projectErrors": 1 if project_copy and project_copy.get("status") in {"missing", "error"} else 0,
                "discoveredSizeBytes": sum(normalize_size_bytes(item.get("sizeBytes")) for item in manifest_payload["items"]),
                "selectedSizeBytes": total_bytes,
                "copiedSizeBytes": sum(item["sizeBytes"] for item in copied),
            },
            "copied": copied,
            "skipped": skipped,
            "missing": missing,
            "filtered": filtered,
            "errors": errors,
            "projectFile": project_copy,
        }
        report_path = os.path.join(destination, "media_copy_report.json")
        with open(report_path, "w", encoding="utf8") as report_handle:
            json.dump(report, report_handle, ensure_ascii=False, indent=2)
        report["reportPath"] = report_path
        if cancelled:
            return {"event": "copy_cancelled", "data": report}
        return {"event": "copy", "data": report}


def launch() -> None:
    if TkinterDnD is not None:
        root = TkinterDnD.Tk()
    else:
        root = tk.Tk()
    PRProjPackagerApp(root)
    root.mainloop()


if __name__ == "__main__":
    launch()
