#!/usr/bin/env python3
"""FileCortex GUI Application.

A tkinter-based workspace management tool for analyzing and organizing
project files with context generation for LLM workflows.
"""

import contextlib
import os
import pathlib
import queue
import subprocess
import sys
import threading
import tkinter as tk
from tkinter import (
    filedialog,
    messagebox,
    scrolledtext,
    simpledialog,
    ttk,
)

from file_cortex_core import (
    ActionBridge,
    BatchRenameWindow,
    ContextFormatter,
    DataManager,
    DuplicateFinderWindow,
    FileOps,
    FileUtils,
    FormatUtils,
    PathValidator,
    ProjectConfig,
    SearchWorker,
    __version__,
    logger,
)

SEARCH_POLL_MS = 100


def get_preview_limit(dm: DataManager) -> int:
    """Gets preview limit from global settings (default 1MB)."""
    mb = dm.config.global_settings.preview_limit_mb
    return int(mb * 1024 * 1024)


class FileCortexApp:
    """Main application window for FileCortex."""

    def __init__(self, root: tk.Tk) -> None:
        """Initializes the FileCortex application.

        Args:
            root: The root tkinter window.
        """
        self.root = root
        self.root.title(f"FileCortex v{__version__} | 工业级分析助手")
        self.root.geometry("1280x850")

        self.data_mgr = DataManager()
        if self.data_mgr.load_warning:
            messagebox.showwarning("配置恢复", self.data_mgr.load_warning)
        self._closing = threading.Event()
        self.current_dir: pathlib.Path | None = None
        self.current_proj_config: ProjectConfig | None = None
        self.search_thread: threading.Thread | None = None
        self.staging_files: list[str] = []
        self.stop_event = threading.Event()
        self.result_queue: queue.Queue[dict] = queue.Queue()

        self.search_mode_var = tk.StringVar(value="smart")
        self.exclude_var = tk.StringVar()
        self.current_group_var = tk.StringVar()
        self.search_include_dirs_var = tk.BooleanVar(value=False)
        self.is_inverse_var = tk.BooleanVar(value=False)
        self.case_sensitive_var = tk.BooleanVar(value=False)
        self.recursive_copy_var = tk.BooleanVar(value=True)
        self.use_gitignore_var = tk.BooleanVar(value=True)
        self.selected_template_var = tk.StringVar(value="None")
        self.export_format_var = tk.StringVar(value="markdown")
        self.positive_tags: list[str] = []
        self.negative_tags: list[str] = []
        self.current_preview_path: pathlib.Path | None = None
        self.is_editing = False
        # Snapshot of the last loaded (or saved) preview content; used by
        # the unsaved-edit guard in on_tree_select_preview.
        self._last_loaded_preview: str | None = None
        self.active_tree = None  # set on context-menu open; guarded elsewhere
        # L1: dead `results_count` state removed (was written, never read).

        self._init_ui()
        self._init_context_menu()

        last_dir = self.data_mgr.config.last_directory
        if last_dir and os.path.exists(last_dir):
            try:
                self.load_project(last_dir)
            except Exception:
                logger.exception(f"Failed to auto-load last project {last_dir}")

    def _init_ui(self) -> None:
        """Initializes the user interface components."""
        self._setup_styles()
        self._init_menu()
        self._init_top_bar()
        self._init_main_body()
        self._init_status_bar()

    def _setup_styles(self) -> None:
        """Configures ttk styles for the application."""
        self.style = ttk.Style()
        try:
            if sys.platform == "win32":
                self.style.theme_use("vista")
            else:
                self.style.theme_use("clam")
        except Exception:
            pass

        self.style.configure("Accent.TButton", font=("Segoe UI", 9, "bold"))
        self.style.configure("Treeview", rowheight=25, font=("Segoe UI", 9))
        self.style.configure("Treeview.Heading", font=("Segoe UI", 9, "bold"))

        self.mono_font = ("Consolas", 10)
        self.ui_font = ("Segoe UI", 9)

    def _init_top_bar(self) -> None:
        """Initializes the top navigation bar."""
        top_bar = ttk.Frame(self.root, padding=5)
        top_bar.pack(fill=tk.X)
        ttk.Button(top_bar, text="📁 浏览", command=self.on_browse).pack(
            side=tk.LEFT, padx=5
        )
        ttk.Button(top_bar, text="🔄 刷新", command=self.on_refresh).pack(
            side=tk.LEFT, padx=5
        )

        self.btn_pin = ttk.Button(
            top_bar, text="☆", width=3, command=self.on_toggle_pin
        )
        self.btn_pin.pack(side=tk.LEFT, padx=2)

        self.lbl_project = ttk.Label(
            top_bar, text="请打开项目路径", font=("Segoe UI", 9)
        )
        self.lbl_project.pack(side=tk.LEFT, padx=10, pady=2)
        ttk.Button(
            top_bar, text="🌲 复制项目结构", command=self.copy_project_tree
        ).pack(side=tk.RIGHT, padx=5)

    def _init_main_body(self) -> None:
        """Initializes the main body layout with notebooks."""
        self.main_paned = tk.PanedWindow(
            self.root,
            orient=tk.HORIZONTAL,
            sashwidth=4,
            sashrelief=tk.RAISED,
            bg="#f0f0f0",
        )
        self.main_paned.pack(fill=tk.BOTH, expand=True, padx=2, pady=2)

        self.left_nav = ttk.Notebook(self.main_paned)
        self.main_paned.add(self.left_nav)

        self.tab_search_frame = ttk.Frame(self.left_nav)
        self.left_nav.add(self.tab_search_frame, text="🔍 搜索")
        self._init_search_tab()

        self.tab_tree_frame = ttk.Frame(self.left_nav)
        self.left_nav.add(self.tab_tree_frame, text="📂 浏览")
        self._init_project_tree_tab()

        self._init_preview_area()

        self.right_nav = ttk.Notebook(self.main_paned)
        self.main_paned.add(self.right_nav)
        self.tab_staging = ttk.Frame(self.right_nav)
        self.right_nav.add(self.tab_staging, text="🛒 清单")
        self._init_staging_tab()
        self.tab_fav = ttk.Frame(self.right_nav)
        self.right_nav.add(self.tab_fav, text="📚 收藏")
        self._init_fav_tab()
        self.tab_tools = ttk.Frame(self.right_nav)
        self.right_nav.add(self.tab_tools, text="⚙️ 工具")
        self._init_tools_tab()

    def _init_preview_area(self) -> None:
        """Initializes the file preview area."""
        self.preview_frame = ttk.LabelFrame(
            self.main_paned, text="📄 内容预览 (只读)", padding=5
        )
        self.main_paned.add(self.preview_frame)

        self.preview_ctrl = ttk.Frame(self.preview_frame)
        self.preview_ctrl.pack(fill=tk.X, pady=(0, 2))

        self.search_frame = ttk.Frame(self.preview_ctrl)
        ttk.Label(self.search_frame, text="🔍 查找:").pack(side=tk.LEFT)
        self.preview_search_var = tk.StringVar()
        self.preview_search_entry = ttk.Entry(
            self.search_frame,
            textvariable=self.preview_search_var,
            width=20,
        )
        self.preview_search_entry.pack(side=tk.LEFT, padx=5)
        self.preview_search_entry.bind("<Return>", lambda e: self.find_in_preview())
        self.preview_search_entry.bind(
            "<Escape>", lambda e: self.toggle_preview_search(False)
        )
        ttk.Button(self.search_frame, text="下一个", command=self.find_in_preview).pack(
            side=tk.LEFT
        )
        ttk.Button(
            self.search_frame,
            text="×",
            width=2,
            command=lambda: self.toggle_preview_search(False),
        ).pack(side=tk.LEFT, padx=2)

        self.btn_edit_save = ttk.Button(
            self.preview_ctrl,
            text="✏️ 开启编辑",
            command=self.toggle_preview_edit,
            state=tk.DISABLED,
        )
        self.btn_edit_save.pack(side=tk.RIGHT)

        self.preview_text = scrolledtext.ScrolledText(
            self.preview_frame, font=self.mono_font, undo=True
        )
        self.preview_text.pack(fill=tk.BOTH, expand=True)
        self.preview_text.config(state=tk.DISABLED)

        self.preview_text.bind(
            "<Control-f>", lambda e: self.toggle_preview_search(True)
        )
        self.preview_text.tag_config("match", background="yellow", foreground="black")

    def toggle_preview_search(self, show: bool = True) -> None:
        """Toggles the preview search bar visibility.

        Args:
            show: Whether to show or hide the search bar.
        """
        if show:
            self.search_frame.pack(side=tk.LEFT, padx=5)
            self.preview_search_entry.focus_set()
        else:
            self.search_frame.pack_forget()
            self.preview_text.tag_remove("match", "1.0", tk.END)

    def find_in_preview(self) -> None:
        """Searches for text in the preview area."""
        query = self.preview_search_var.get()
        if not query:
            return

        start_pos = self.preview_text.index(tk.INSERT)
        pos = self.preview_text.search(query, start_pos, stopindex=tk.END, nocase=True)

        if not pos:
            pos = self.preview_text.search(query, "1.0", stopindex=tk.END, nocase=True)

        if pos:
            self.preview_text.tag_remove("match", "1.0", tk.END)
            end_pos = f"{pos}+{len(query)}c"
            self.preview_text.tag_add("match", pos, end_pos)
            self.preview_text.mark_set(tk.INSERT, end_pos)
            self.preview_text.see(pos)
        else:
            self.show_status("未找到匹配项", is_error=True)

    def _init_status_bar(self) -> None:
        """Initializes the status bar at the bottom."""
        self.status_frame = ttk.Frame(self.root, relief=tk.SUNKEN, padding=2)
        self.status_frame.pack(fill=tk.X, side=tk.BOTTOM)
        self.lbl_status = ttk.Label(self.status_frame, text="就绪", foreground="#555")
        self.lbl_status.pack(side=tk.LEFT, padx=5)

        self.lbl_stats = ttk.Label(self.status_frame, text="清单: 0 文件 | 0 Tokens")
        self.lbl_stats.pack(side=tk.RIGHT, padx=5)

    def show_status(self, message: str, is_error: bool = False) -> None:
        """Displays a status message with optional error styling.

        Args:
            message: The message to display.
            is_error: Whether to style as an error.
        """
        color = "#ef4444" if is_error else "#10b981"
        self.lbl_status.config(text=message, foreground=color)
        # Cancel the previous restore timer: back-to-back messages would
        # otherwise let an old timer prematurely grey out the newest one.
        if getattr(self, "_status_after_id", None):
            self.root.after_cancel(self._status_after_id)
        self._status_after_id = self.root.after(
            3000, lambda: self.lbl_status.config(foreground="#555")
        )

    def _copy_to_clipboard(self, text: str) -> None:
        """Copies text to the system clipboard.

        Args:
            text: The text to copy.
        """
        self.root.clipboard_clear()
        self.root.clipboard_append(text)

    def _init_search_tab(self) -> None:
        """Initializes the search tab with input fields and results tree."""
        f = self.tab_search_frame
        ctrl = ttk.Frame(f, padding=5)
        ctrl.pack(fill=tk.X)
        ttk.Label(ctrl, text="排除:").pack(side=tk.LEFT)
        ttk.Entry(ctrl, textvariable=self.exclude_var).pack(
            side=tk.LEFT, fill=tk.X, expand=True, padx=5
        )

        s_box = ttk.Frame(f, padding=5)
        s_box.pack(fill=tk.X)
        self.search_var = tk.StringVar()
        self.search_entry = ttk.Entry(s_box, textvariable=self.search_var)
        self.search_entry.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.search_entry.bind("<Return>", lambda e: self.add_search_tag())
        ttk.Button(s_box, text="🔍 搜索", command=self.trigger_search).pack(
            side=tk.LEFT, padx=5
        )

        self.tag_bar = ttk.Frame(f, padding=(5, 0))
        self.tag_bar.pack(fill=tk.X)

        m_box = ttk.Frame(f, padding=2)
        m_box.pack(fill=tk.X)
        for v, t in {
            "smart": "智能",
            "exact": "精确",
            "regex": "路径正则",
            "content": "内容",
        }.items():
            ttk.Radiobutton(
                m_box,
                text=t,
                variable=self.search_mode_var,
                value=v,
                command=self.trigger_search,
            ).pack(side=tk.LEFT, padx=2)

        adv_box = ttk.Frame(f, padding=2)
        adv_box.pack(fill=tk.X)
        ttk.Checkbutton(
            adv_box,
            text="反向匹配",
            variable=self.is_inverse_var,
            command=self.trigger_search,
        ).pack(side=tk.LEFT, padx=5)
        ttk.Checkbutton(
            adv_box,
            text="区分大小写",
            variable=self.case_sensitive_var,
            command=self.trigger_search,
        ).pack(side=tk.LEFT, padx=5)
        ttk.Checkbutton(
            adv_box,
            text="包括目录",
            variable=self.search_include_dirs_var,
            command=self.trigger_search,
        ).pack(side=tk.LEFT, padx=5)

        tree_container = ttk.Frame(f)
        tree_container.pack(fill=tk.BOTH, expand=True)

        self.tree_search = ttk.Treeview(
            tree_container,
            columns=("abs_path", "file", "path", "size", "mtime", "ext"),
            show="headings",
            selectmode="extended",
        )
        vsb = ttk.Scrollbar(
            tree_container, orient="vertical", command=self.tree_search.yview
        )
        self.tree_search.configure(yscrollcommand=vsb.set)
        vsb.pack(side=tk.RIGHT, fill=tk.Y)
        self.tree_search.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        self.tree_search.heading(
            "file",
            text="文件名",
            command=lambda: self.sort_tree_column(self.tree_search, "file", False),
        )
        self.tree_search.column("file", width=120)
        self.tree_search.heading(
            "path",
            text="相对路径",
            command=lambda: self.sort_tree_column(self.tree_search, "path", False),
        )
        self.tree_search.column("path", width=150)
        self.tree_search.heading(
            "size",
            text="大小",
            command=lambda: self.sort_tree_column(self.tree_search, "size", False),
        )
        self.tree_search.column("size", width=80)
        self.tree_search.heading(
            "mtime",
            text="修改时间",
            command=lambda: self.sort_tree_column(self.tree_search, "mtime", False),
        )
        self.tree_search.column("mtime", width=120)
        self.tree_search.heading(
            "ext",
            text="类型",
            command=lambda: self.sort_tree_column(self.tree_search, "ext", False),
        )
        self.tree_search.column("ext", width=60)

        self.tree_search.column("#0", width=0, stretch=False)
        self.tree_search.column("abs_path", width=0, stretch=False)

        self.tree_search.bind("<<TreeviewSelect>>", self.on_tree_select_preview)
        self.tree_search.bind("<Double-1>", lambda e: self.add_selected_to_staging())

    def _init_project_tree_tab(self) -> None:
        """Initializes the project tree tab."""
        tree_container = ttk.Frame(self.tab_tree_frame)
        tree_container.pack(fill=tk.BOTH, expand=True)
        self.tree_proj = ttk.Treeview(
            tree_container, show="tree", selectmode="extended"
        )
        vsb = ttk.Scrollbar(
            tree_container, orient="vertical", command=self.tree_proj.yview
        )
        self.tree_proj.configure(yscrollcommand=vsb.set)
        vsb.pack(side=tk.RIGHT, fill=tk.Y)
        self.tree_proj.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self.tree_proj.bind("<<TreeviewSelect>>", self.on_tree_select_preview)
        self.tree_proj.bind("<Double-1>", self.on_tree_double_click)
        self.tree_proj.bind("<<TreeviewOpen>>", self.on_tree_expand)

    def _init_fav_tab(self) -> None:
        """Initializes the favorites tab."""
        c = ttk.Frame(self.tab_fav, padding=5)
        c.pack(fill=tk.X)
        self.combo_groups = ttk.Combobox(
            c,
            textvariable=self.current_group_var,
            state="readonly",
            width=15,
        )
        self.combo_groups.pack(side=tk.LEFT, padx=5)
        self.combo_groups.bind("<<ComboboxSelected>>", self.on_group_changed)
        ttk.Button(c, text="➕", width=3, command=self.create_group).pack(side=tk.LEFT)

        tree_container = ttk.Frame(self.tab_fav)
        tree_container.pack(fill=tk.BOTH, expand=True)
        self.tree_fav = ttk.Treeview(
            tree_container, columns=("path",), show="tree", selectmode="extended"
        )
        vsb = ttk.Scrollbar(
            tree_container, orient="vertical", command=self.tree_fav.yview
        )
        self.tree_fav.configure(yscrollcommand=vsb.set)
        vsb.pack(side=tk.RIGHT, fill=tk.Y)
        self.tree_fav.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        ttk.Button(
            self.tab_fav, text="⬇ 载入到清单", command=self.load_group_to_staging
        ).pack(fill=tk.X)

    def _init_staging_tab(self) -> None:
        """Initializes the staging (file list) tab."""
        f_box = ttk.Frame(self.tab_staging, padding=5)
        f_box.pack(fill=tk.X)
        ttk.Label(f_box, text="🔍 过滤:").pack(side=tk.LEFT)
        self.staging_filter_var = tk.StringVar()
        self.staging_filter_var.trace_add("write", lambda *a: self._schedule_staging_filter())
        ttk.Entry(f_box, textvariable=self.staging_filter_var).pack(
            side=tk.LEFT, fill=tk.X, expand=True, padx=2
        )

        tree_container = ttk.Frame(self.tab_staging)
        tree_container.pack(fill=tk.BOTH, expand=True)

        self.tree_staging = ttk.Treeview(
            tree_container,
            columns=("path", "size"),
            show="tree headings",
            selectmode="extended",
        )
        vsb = ttk.Scrollbar(
            tree_container, orient="vertical", command=self.tree_staging.yview
        )
        self.tree_staging.configure(yscrollcommand=vsb.set)
        vsb.pack(side=tk.RIGHT, fill=tk.Y)
        self.tree_staging.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        self.tree_staging.heading("#0", text="文件")
        self.tree_staging.column("#0", width=150)
        self.tree_staging.column("path", width=0, stretch=False)
        self.tree_staging.heading("size", text="大小")
        self.tree_staging.column("size", width=80)

        self.staging_menu = tk.Menu(self.root, tearoff=0)
        self.staging_menu.add_command(
            label="移除选中", command=self.remove_staging_selection
        )
        self.staging_menu.add_command(
            label="移除当前过滤出的所有文件",
            command=self.remove_filtered_from_staging,
        )
        self.staging_menu.add_separator()
        self.staging_menu.add_command(label="清空清单", command=self.clear_staging)
        self.tree_staging.bind(
            "<Button-3>", lambda e: self.staging_menu.post(e.x_root, e.y_root)
        )

        act = ttk.Frame(self.tab_staging, padding=5)
        act.pack(fill=tk.X)

        tpl_row = ttk.Frame(act)
        tpl_row.pack(fill=tk.X, pady=2)
        ttk.Label(tpl_row, text="📋 模板:").pack(side=tk.LEFT, padx=2)
        self.combo_templates = ttk.Combobox(
            tpl_row, textvariable=self.selected_template_var, state="readonly"
        )
        self.combo_templates.pack(side=tk.LEFT, fill=tk.X, expand=True)

        fmt_row = ttk.Frame(act)
        fmt_row.pack(fill=tk.X, pady=2)
        ttk.Label(fmt_row, text="📋 格式:").pack(side=tk.LEFT, padx=2)
        ttk.Radiobutton(
            fmt_row,
            text="MD",
            variable=self.export_format_var,
            value="markdown",
        ).pack(side=tk.LEFT)
        ttk.Radiobutton(
            fmt_row, text="XML", variable=self.export_format_var, value="xml"
        ).pack(side=tk.LEFT)

        ttk.Button(
            act,
            text="🚀 导出工作区上下文",
            command=self.copy_all_staging_content,
        ).pack(fill=tk.X, pady=2)

        btn_row = ttk.Frame(act)
        btn_row.pack(fill=tk.X)
        ttk.Button(
            btn_row,
            text="➕ 智能全选",
            command=self.on_stage_all,
        ).pack(side=tk.LEFT, fill=tk.X, expand=True)
        ttk.Button(
            btn_row,
            text="🔗 复制路径",
            command=self.on_copy_staged_paths,
        ).pack(side=tk.LEFT, fill=tk.X, expand=True)
        ttk.Button(btn_row, text="清空", command=self.clear_staging).pack(
            side=tk.LEFT, fill=tk.X, expand=True
        )
        ttk.Button(btn_row, text="移除", command=self.remove_staging_selection).pack(
            side=tk.LEFT, fill=tk.X, expand=True
        )

    def _init_tools_tab(self) -> None:
        """Initializes the tools tab with action panels."""
        f = self.tab_tools
        self.tools_scroll = scrolledtext.ScrolledText(
            f,
            height=5,
            font=("Consolas", 9),
            bg="#1e1e1e",
            fg="#d4d4d4",
        )
        self.tools_scroll.pack(fill=tk.BOTH, expand=True, padx=5, pady=5)
        self.tools_scroll.config(state=tk.DISABLED)
        self.tools_scroll.tag_config("green", foreground="#4ade80")
        self.tools_scroll.tag_config("red", foreground="#f87171")
        self.tools_scroll.tag_config("cyan", foreground="#38bdf8")
        self.tools_scroll.tag_config("yellow", foreground="#facc15")

        action_frame = ttk.Frame(f, padding=5)
        action_frame.pack(fill=tk.X)

        cat_group = ttk.LabelFrame(action_frame, text="⚡ 快速分类 (移动)", padding=5)
        cat_group.pack(fill=tk.X, pady=(0, 5))
        self.cat_btn_frame = ttk.Frame(cat_group)
        self.cat_btn_frame.pack(fill=tk.X)

        tool_group = ttk.LabelFrame(action_frame, text="🛠️ 工具集 (脚本)", padding=5)
        tool_group.pack(fill=tk.X)
        self.tool_btn_frame = ttk.Frame(tool_group)
        self.tool_btn_frame.pack(fill=tk.X)

        ttk.Separator(f, orient=tk.HORIZONTAL).pack(fill=tk.X, pady=10)
        ttk.Button(
            f,
            text="🕵️ 查找重复文件 (SHA256)",
            command=self.open_duplicate_finder,
        ).pack(fill=tk.X, padx=5)

    def _init_context_menu(self) -> None:
        """Initializes the context menu for tree views."""
        self.context_menu = tk.Menu(self.root, tearoff=0)
        self.context_menu.add_command(
            label="📂 所在文件夹", command=self.ctx_open_location
        )
        self.context_menu.add_command(label="📄 打开文件", command=self.ctx_open_file)
        self.context_menu.add_separator()
        self.context_menu.add_command(
            label="📋 复制文件 (OS)", command=self.ctx_copy_file_to_os
        )
        self.context_menu.add_command(
            label="🔗 复制路径", command=self.ctx_copy_path_to_clipboard
        )
        self.context_menu.add_command(
            label="🧬 复制路径 (高级)...",
            command=self.ctx_collect_paths,
        )
        self.context_menu.add_separator()
        self.context_menu.add_command(
            label="➕ 添加到清单", command=self.ctx_add_to_staging
        )
        self.context_menu.add_separator()
        self.context_menu.add_command(label="✏️ 重命名", command=self.ctx_rename_file)
        self.context_menu.add_command(label="✂️ 移动至...", command=self.ctx_move_file)
        self.context_menu.add_separator()
        self.context_menu.add_command(
            label="⭐ 收藏至当前组", command=self.ctx_add_to_favorites
        )
        self.context_menu.add_separator()
        self.context_tool_menu = tk.Menu(self.context_menu, tearoff=0)
        self.context_menu.add_cascade(
            label="🛠️ 执行自定义工具", menu=self.context_tool_menu
        )
        self.context_menu.add_separator()
        self.context_menu.add_command(label="🗑️ 删除", command=self.ctx_delete_file)
        for t in [
            self.tree_search,
            self.tree_fav,
            self.tree_proj,
        ]:
            # NOTE: tree_staging is deliberately NOT rebound here: Tk's
            # bind() replaces handlers, and the staging tab has its own
            # dedicated menu (remove-selection / remove-filtered / clear).
            t.bind("<Button-3>", self.show_context_menu)

    def refresh_context_tools_menu(self) -> None:
        """Refreshes the context-menu tool submenu from project configuration."""
        self.context_tool_menu.delete(0, tk.END)
        tools = self.current_proj_config.custom_tools if self.current_proj_config else {}
        if not tools:
            self.context_tool_menu.add_command(label="(无可用工具)", state=tk.DISABLED)
            return

        for tool_name in sorted(tools):
            self.context_tool_menu.add_command(
                label=tool_name,
                command=lambda name=tool_name: self.ctx_execute_custom_tool(name),
            )

    def _is_within_project(self, p: pathlib.Path | str | None) -> bool:
        """Checks whether a path is safely inside the current project root.

        Centralized sandbox gate for all desktop file operations. Returns
        False when no project is loaded or the path escapes the workspace.
        """
        if not self.current_dir or not p:
            return False
        return PathValidator.is_safe(str(p), str(self.current_dir))

    def _validate_project_or_alert(self, path_str: str) -> bool:
        """Validates a project path through the security gate.

        Mirrors the CLI/MCP/Web entry points which all call
        ``PathValidator.validate_project``. Shows a Tk error dialog on failure.
        Returns True when the path is safe to register as a project root.
        """
        try:
            PathValidator.validate_project(path_str)
            return True
        except FileNotFoundError as e:
            messagebox.showerror("路径无效", str(e))
        except NotADirectoryError as e:
            messagebox.showerror("路径无效", str(e))
        except PermissionError as e:
            messagebox.showerror("安全限制", str(e))
        return False

    def on_browse(self, fixed_path: str | None = None) -> None:
        """Opens a directory browser dialog.

        Args:
            fixed_path: Optional fixed path to load directly.
        """
        path = fixed_path if fixed_path else filedialog.askdirectory()
        if not path:
            return

        if not self._validate_project_or_alert(path):
            return

        if fixed_path:
            FileUtils.clear_cache()

        self.current_dir = pathlib.Path(path)
        self.lbl_project.config(text=f"📂 {path}")
        self.load_project(path)

    def on_refresh(self) -> None:
        """Refreshes the current project view."""
        if self.current_dir:
            FileUtils.clear_cache()
            self.save_project_settings()
            self.load_project(str(self.current_dir))
        else:
            self.show_status("请先浏览一个项目", is_error=True)

    def save_project_settings(self) -> None:
        """Saves current project UI settings to config."""
        if self.current_proj_config:
            self.current_proj_config.excludes = self.exclude_var.get()
            ss = self.current_proj_config.search_settings
            ss.mode = self.search_mode_var.get()
            ss.case_sensitive = self.case_sensitive_var.get()
            ss.inverse = self.is_inverse_var.get()
            ss.include_dirs = self.search_include_dirs_var.get()
            self.data_mgr.save()
            self.lbl_status.config(text="项目配置已保存")

    def load_project(self, path_str: str) -> None:
        """Loads a project into the application.

        Args:
            path_str: The project root path to load.
        """
        # H5: route every project load through the security gate so the
        # desktop entry point matches CLI/MCP/Web behavior.
        if not self._validate_project_or_alert(path_str):
            return

        self.lbl_status.config(text="正在加载项目...")

        self.tree_proj.delete(*self.tree_proj.get_children())
        self.tree_search.delete(*self.tree_search.get_children())

        self.current_dir = pathlib.Path(path_str)
        self.lbl_project.config(text=f"📂 {path_str}")
        self.current_proj_config = self.data_mgr.get_project_data_obj(path_str)

        ss = self.current_proj_config.search_settings
        self.search_mode_var.set(ss.mode)
        self.case_sensitive_var.set(ss.case_sensitive)
        self.is_inverse_var.set(ss.inverse)
        self.search_include_dirs_var.set(ss.include_dirs)
        self.exclude_var.set(self.current_proj_config.excludes)
        self._update_pin_button()

        # M6: reset preview/edit state so a stale path from the previous
        # project cannot be saved into after switching projects.
        self.current_preview_path = None
        self.is_editing = False
        if hasattr(self, "preview_text"):
            self.preview_text.config(state=tk.NORMAL)
            self.preview_text.delete("1.0", tk.END)
            self.preview_text.config(state=tk.DISABLED)
        if hasattr(self, "btn_edit_save"):
            self.btn_edit_save.config(text="✏️ 开启编辑")
        if hasattr(self, "staging_filter_var"):
            self.staging_filter_var.set("")

        self.data_mgr.add_to_recent(path_str)
        self._update_history_menus()

        # M1: populate the favorites group combo and sync the selected group
        # so pre-existing groups are visible immediately after load.
        self.update_group_combo()
        if hasattr(self, "current_group_var"):
            grp = self.current_proj_config.current_group or "Default"
            if grp not in self.current_proj_config.groups:
                group_keys = list(self.current_proj_config.groups.keys())
                grp = group_keys[0] if group_keys else "Default"
            self.current_group_var.set(grp)

        self.refresh_fav_tree()
        self.refresh_tools_ui()
        self.refresh_context_tools_menu()
        self.refresh_staging_ui()
        self.refresh_template_combo()
        self._refresh_tree()
        self.update_stats()
        self.trigger_search()
        # trigger_search() only sets the transient "扫描中..." status; the
        # poller replaces it on completion. Do NOT overwrite it here with a
        # premature "ready" while the scan is still running.

    def on_stage_all(self) -> None:
        """Adds all files from project to staging list."""
        if not self.current_dir:
            return

        mode = messagebox.askquestion(
            "选择添加模式",
            "是否递归添加项目下所有非忽略文件？\n\n"
            "[Yes] 递归添加所有文件\n[No] 仅添加顶级文件夹",
            icon="question",
        )

        stage_mode = "files" if mode == "yes" else "top_folders"
        manual_excludes = self.exclude_var.get().split()
        use_gitignore = self.use_gitignore_var.get()
        root_dir = self.current_dir

        if getattr(self, "_stage_all_in_flight", False):
            self.show_status("全选添加正在进行中", is_error=True)
            return
        self._stage_all_in_flight = True
        self.show_status("正在扫描项目...")

        def run_stage_all() -> None:
            try:
                items = FileUtils.get_project_items(
                    str(root_dir),
                    manual_excludes,
                    use_gitignore=use_gitignore,
                    mode=stage_mode,
                    stop_event=self._closing,
                )
                added = self.data_mgr.batch_stage(str(root_dir), items)
                error = None
            except Exception as exc:
                added = 0
                error = exc
            try:
                self.root.after(
                    0, lambda: self._finish_stage_all(added, error)
                )
            except Exception:
                logger.exception("Failed to schedule stage-all completion")

        threading.Thread(target=run_stage_all, daemon=True).start()

    def _finish_stage_all(self, added: int, error: Exception | None) -> None:
        """Applies an asynchronous stage-all result on the Tk main thread."""
        self._stage_all_in_flight = False
        if error is not None:
            messagebox.showerror("错误", f"全选添加失败: {error}")
            return
        self.show_status(f"已成功添加 {added} 个项目到清单")
        self.load_project(str(self.current_dir))

    def refresh_tools_ui(self) -> None:
        """Refreshes the tools tab buttons."""
        if not self.current_proj_config:
            return
        for w in self.cat_btn_frame.winfo_children():
            w.destroy()
        for w in self.tool_btn_frame.winfo_children():
            w.destroy()

        cats = self.current_proj_config.quick_categories
        for name in cats:
            ttk.Button(
                self.cat_btn_frame,
                text=name,
                width=10,
                command=lambda n=name: self.on_categorize_staged(n),
            ).pack(side=tk.LEFT, padx=2)

        tools = self.current_proj_config.custom_tools
        for name in tools:
            ttk.Button(
                self.tool_btn_frame,
                text=name,
                width=10,
                command=lambda n=name: self.on_execute_tool_staged(n),
            ).pack(side=tk.LEFT, padx=2)

    def refresh_template_combo(self) -> None:
        """Refreshes the template dropdown."""
        if not self.current_proj_config:
            return
        templates = self.current_proj_config.prompt_templates
        vals = ["None"] + list(templates.keys())
        self.combo_templates["values"] = vals
        if self.selected_template_var.get() not in vals:
            self.selected_template_var.set("None")

    def on_categorize_staged(self, cat_name: str) -> None:
        """Categorizes staged files into the specified category.

        Args:
            cat_name: The category name to move files to.
        """
        if not self.staging_files:
            return
        try:
            moved = FileOps.batch_categorize(
                str(self.current_dir), self.staging_files, cat_name
            )
            self.show_status(f"已将 {len(moved)} 个文件移动至 {cat_name}")
            self.staging_files = [
                path for path in self.staging_files if pathlib.Path(path).exists()
            ]
            if self.current_proj_config:
                self.current_proj_config.staging_list = list(self.staging_files)
                self.data_mgr.save()
            self.on_refresh()
        except Exception as e:
            messagebox.showerror("错误", str(e))

    def on_execute_tool_staged(self, tool_name: str) -> None:
        """Executes a custom tool on staged files.

        Args:
            tool_name: The name of the tool to execute.
        """
        if not self.staging_files:
            messagebox.showwarning("提示", "执行工具前，请先添加文件到清单。")
            return

        self.execute_tool_on_paths(
            tool_name, [pathlib.Path(p_str) for p_str in self.staging_files]
        )

    def execute_tool_on_paths(
        self, tool_name: str, paths: list[pathlib.Path]
    ) -> None:
        """Executes a configured custom tool on the provided paths.

        Runs in a background thread so a slow tool (up to FCTX_EXEC_TIMEOUT,
        default 300s per file) does not freeze the Tk main thread; results
        are rendered back on the main thread via ``root.after``.
        """
        if not self.current_dir or not paths:
            return

        if not self.current_proj_config:
            return
        template = self.current_proj_config.custom_tools.get(tool_name)
        if not template:
            return

        # One tool run at a time: repeated clicks would otherwise spawn
        # parallel threads running the SAME external commands on the same
        # files concurrently.
        if getattr(self, "_tool_run_in_flight", False):
            self.show_status("上一个工具执行尚未结束", is_error=True)
            return

        # H3: never hand an out-of-workspace path to an external tool
        # (tool templates may run with shell=True).
        safe_paths = [p for p in paths if self._is_within_project(p)]
        if not safe_paths:
            logger.warning("Tool exec skipped: no paths inside the project root.")
            return

        self.tools_scroll.config(state=tk.NORMAL)
        self.tools_scroll.insert(tk.END, f"\n> 执行: {tool_name}\n", "cyan")
        self.tools_scroll.config(state=tk.DISABLED)
        self.tools_scroll.see(tk.END)

        root_str = str(self.current_dir)
        self._tool_run_in_flight = True

        def run_in_background() -> None:
            results: list[tuple[str, dict]] = []
            for path_obj in safe_paths:
                res = ActionBridge.execute_tool(template, str(path_obj), root_str)
                results.append((path_obj.name, res))
            try:
                self.root.after(0, lambda: self._render_tool_results(results))
            except Exception:
                logger.exception("Failed to schedule tool result rendering")

        threading.Thread(target=run_in_background, daemon=True).start()

    def _render_tool_results(self, results: list[tuple[str, dict]]) -> None:
        """Renders tool execution results on the Tk main thread."""
        self._tool_run_in_flight = False
        try:
            self.tools_scroll.config(state=tk.NORMAL)
            for file_name, res in results:
                if "error" in res:
                    self.tools_scroll.insert(
                        tk.END,
                        f"FAIL: {file_name} - {res['error']}\n",
                        "red",
                    )
                else:
                    tag = "green" if res["exit_code"] == 0 else "red"
                    self.tools_scroll.insert(
                        tk.END,
                        f"DONE: {file_name} (Exit: {res['exit_code']})\n",
                        tag,
                    )
                    if res["stdout"]:
                        out_text = res["stdout"][:200]
                        self.tools_scroll.insert(
                            tk.END, f"  - {out_text.strip()}\n", "yellow"
                        )
            self.tools_scroll.see(tk.END)
        except Exception:
            logger.exception(
                "Failed to render tool results (window may have been closed)"
            )
        finally:
            # Keep the log read-only even when rendering failed midway.
            with contextlib.suppress(Exception):
                self.tools_scroll.config(state=tk.DISABLED)

    def ctx_execute_custom_tool(self, tool_name: str) -> None:
        """Executes a custom tool for the current context-menu selection."""
        paths = self._get_ctx_paths()
        if not paths:
            return
        self.execute_tool_on_paths(tool_name, paths)
        self.show_status(f"已对 {len(paths)} 个项目执行工具: {tool_name}")

    def _refresh_tree(self) -> None:
        """Refreshes the project directory tree view."""
        for item in self.tree_proj.get_children():
            self.tree_proj.delete(item)
        root_node = self.tree_proj.insert(
            "", "end", text=f"📁 {self.current_dir.name}", open=True
        )
        self.populate_tree(root_node, self.current_dir)

    def update_stats(self) -> None:
        """Updates the statistics display with debouncing."""
        if not self.current_dir:
            return

        if hasattr(self, "_stats_timer") and self._stats_timer:
            self.root.after_cancel(self._stats_timer)

        self.lbl_stats.config(text="清单: 正在计算...")
        self._stats_timer = self.root.after(300, self._run_stats_calc_thread)

    def _run_stats_calc_thread(self) -> None:
        """Background thread for calculating file statistics."""
        # H4: Tk is not thread-safe, so snapshot all Tk Variable values and a
        # shallow copy of the staging list ON THE MAIN THREAD here, then pass
        # the immutable snapshots into the worker. Previously the worker read
        # self.exclude_var.get() / self.use_gitignore_var.get() and iterated
        # the live self.staging_files list, risking Tcl corruption and
        # "list changed size during iteration" errors.
        ex_str = self.exclude_var.get()
        use_git = self.use_gitignore_var.get()
        staging_snapshot = list(self.staging_files)
        current_dir_str = str(self.current_dir) if self.current_dir else None

        def run_calc() -> None:
            try:
                manual_excludes = [
                    e.strip() for e in ex_str.split() if e.strip()
                ]

                all_files = FileUtils.flatten_paths(
                    staging_snapshot,
                    current_dir_str,
                    manual_excludes,
                    use_git,
                    stop_event=self._closing,
                )

                count = len(all_files)
                total_tokens = 0
                # Token estimation does not need whole files in memory
                # (a staged 500MB log must not be slurped): read the first
                # 1MB and extrapolate proportionally.
                read_cap = 1024 * 1024
                for f_str in all_files:
                    if self._closing.is_set():
                        return
                    p = pathlib.Path(f_str)
                    if p.is_file() and not FileUtils.is_binary(p):
                        try:
                            st_size = p.stat().st_size
                            content = FileUtils.read_text_smart(
                                p, max_bytes=read_cap
                            )
                            tokens = FormatUtils.estimate_tokens(content)
                            if st_size > read_cap:
                                tokens = int(tokens * st_size / read_cap)
                            total_tokens += tokens
                        except Exception:
                            pass

                item_count = len(staging_snapshot)
                self.root.after(
                    0,
                    lambda: self._update_stats_ui(item_count, count, total_tokens),
                )
            except Exception:
                logger.exception("Stats calculation failed")

        threading.Thread(target=run_calc, daemon=True).start()

    def _update_stats_ui(
        self, item_count: int, file_count: int, token_count: int
    ) -> None:
        """Updates the statistics UI elements.

        Args:
            item_count: Number of staged items.
            file_count: Total file count.
            token_count: Estimated token count.
        """
        try:
            threshold = self.data_mgr.config.global_settings.token_threshold
            color = "#ef4444" if token_count > threshold else "#555"
            self.lbl_stats.config(
                text=f"清单: {item_count} 项 ({file_count} 文件) "
                f"| 估算 {FormatUtils.format_number(token_count)} Tokens",
                foreground=color,
            )
        except Exception:
            logger.exception("UI Stats update error")

    def add_search_tag(self, *args: tuple) -> None:
        """Adds a search tag from the search entry."""
        txt = self.search_var.get().strip()
        if not txt:
            self.trigger_search()
            return

        if txt.startswith("-") and len(txt) > 1:
            val = txt[1:].strip()
            if val and val not in self.negative_tags:
                self.negative_tags.append(val)
        elif txt.startswith("/") and txt.endswith("/") and len(txt) > 2:
            if txt not in self.positive_tags:
                self.positive_tags.append(txt)
        else:
            if txt not in self.positive_tags:
                self.positive_tags.append(txt)

        self.search_var.set("")
        self.render_tags()
        self.trigger_search()

    def remove_search_tag(self, tag: str, is_positive: bool = True) -> None:
        """Removes a search tag.

        Args:
            tag: The tag to remove.
            is_positive: Whether the tag is a positive (True) or negative tag.
        """
        if is_positive:
            if tag in self.positive_tags:
                self.positive_tags.remove(tag)
        else:
            if tag in self.negative_tags:
                self.negative_tags.remove(tag)
        self.render_tags()
        self.trigger_search()

    def render_tags(self) -> None:
        """Renders the search tag bar with current tags."""
        for w in self.tag_bar.winfo_children():
            w.destroy()

        if not self.positive_tags and not self.negative_tags:
            return

        btn_clear = tk.Button(
            self.tag_bar,
            text="🗑️ 清空标签",
            bg="#f9fafb",
            bd=0,
            font=("Segoe UI", 8, "italic"),
            fg="gray",
            command=self.clear_all_tags,
        )
        btn_clear.pack(side=tk.RIGHT, padx=5)

        for t in self.positive_tags:
            f = tk.Frame(self.tag_bar, bg="#dcfce7", padx=2, pady=1)
            f.pack(side=tk.LEFT, padx=2, pady=2)
            tk.Label(f, text=t, bg="#dcfce7", font=("Segoe UI", 8)).pack(side=tk.LEFT)
            tk.Button(
                f,
                text="×",
                bg="#dcfce7",
                bd=0,
                font=("Segoe UI", 8, "bold"),
                command=lambda tag=t: self.remove_search_tag(tag, True),
            ).pack(side=tk.LEFT)

        for t in self.negative_tags:
            f = tk.Frame(self.tag_bar, bg="#fee2e2", padx=2, pady=1)
            f.pack(side=tk.LEFT, padx=2, pady=2)
            tk.Label(f, text=f"-{t}", bg="#fee2e2", font=("Segoe UI", 8)).pack(
                side=tk.LEFT
            )
            tk.Button(
                f,
                text="×",
                bg="#fee2e2",
                bd=0,
                font=("Segoe UI", 8, "bold"),
                command=lambda tag=t: self.remove_search_tag(tag, False),
            ).pack(side=tk.LEFT)

    def clear_all_tags(self) -> None:
        """Clears all search tags."""
        self.positive_tags.clear()
        self.negative_tags.clear()
        self.render_tags()
        self.trigger_search()

    def trigger_search(self) -> None:
        """Triggers a new search operation."""
        self._perform_search()

    def _perform_search(self) -> None:
        """Performs the search operation in a background thread."""
        if not self.current_dir:
            return
        if self.search_thread and self.search_thread.is_alive():
            self.stop_event.set()
        for item in self.tree_search.get_children():
            self.tree_search.delete(item)
        self.stop_event = threading.Event()
        self.result_queue = queue.Queue()
        self.lbl_status.config(text="扫描中...")
        max_size = (
            self.current_proj_config.max_search_size_mb
            if self.current_proj_config
            else 5
        )
        self.search_thread = SearchWorker(
            self.current_dir,
            self.search_var.get(),
            self.search_mode_var.get(),
            self.exclude_var.get(),
            self.search_include_dirs_var.get(),
            self.result_queue,
            self.stop_event,
            self.use_gitignore_var.get(),
            is_inverse=self.is_inverse_var.get(),
            case_sensitive=self.case_sensitive_var.get(),
            max_size_mb=max_size,
            positive_tags=list(self.positive_tags),
            negative_tags=list(self.negative_tags),
        )
        self.search_thread.start()
        # One polling chain per search: without the cancel, rapid
        # re-triggers (mode switches, checkboxes) accumulate parallel loops
        # that fight over the same queue and overwrite each other's status.
        if getattr(self, "_poll_after_id", None):
            self.root.after_cancel(self._poll_after_id)
        self.process_queue()

    def process_queue(self) -> None:
        """Processes search results from the queue."""
        try:
            processed_in_this_tick = 0
            while processed_in_this_tick < 100:
                res = self.result_queue.get_nowait()
                if isinstance(res, tuple) and res[0] == "DONE":
                    self.lbl_status.config(
                        text=f"就绪 ({len(self.tree_search.get_children())}项)"
                    )
                    self._poll_after_id = None
                    return
                if isinstance(res, tuple) and res[0] == "ERROR":
                    self.show_status(f"搜索错误: {res[1]}", is_error=True)
                    continue

                try:
                    path_str = res["path"]
                    p = pathlib.Path(path_str)
                    try:
                        rel = p.relative_to(self.current_dir)
                    except ValueError:
                        rel = p.name

                    sz_str = FormatUtils.format_size(res["size"])
                    dt = FormatUtils.format_datetime(res["mtime"])

                    self.tree_search.insert(
                        "",
                        "end",
                        values=(
                            str(p),
                            ("📁 " if p.is_dir() else "📄 ") + p.name,
                            str(rel),
                            sz_str,
                            dt,
                            res["ext"],
                        ),
                    )
                except Exception:
                    logger.exception("Error processing search result")
                processed_in_this_tick += 1
            self._poll_after_id = self.root.after(SEARCH_POLL_MS, self.process_queue)
        except queue.Empty:
            # TOCTOU guard: the worker may have pushed its DONE sentinel in
            # the window between get_nowait() and is_alive(). Keep polling
            # while the thread is alive OR the queue is non-empty.
            if (
                self.search_thread and self.search_thread.is_alive()
            ) or not self.result_queue.empty():
                self._poll_after_id = self.root.after(SEARCH_POLL_MS, self.process_queue)
            else:
                self.lbl_status.config(
                    text=f"就绪 ({len(self.tree_search.get_children())}项)"
                )
                self._poll_after_id = None

    def sort_tree_column(self, tree: ttk.Treeview, col: str, reverse: bool) -> None:
        """Sorts a treeview column.

        Args:
            tree: The treeview to sort.
            col: The column identifier.
            reverse: Whether to reverse sort order.
        """
        items = [(tree.set(k, col), k) for k in tree.get_children("")]

        if col == "size":

            def parse_sz(s: str) -> float:
                try:
                    parts = s.split()
                    if not parts:
                        return 0
                    num = float(parts[0])
                    unit = parts[1].upper() if len(parts) > 1 else ""
                    if "GB" in unit:
                        return num * 1024 * 1024 * 1024
                    if "MB" in unit:
                        return num * 1024 * 1024
                    if "KB" in unit:
                        return num * 1024
                    return num
                except Exception:
                    return 0

            items.sort(key=lambda t: parse_sz(t[0]), reverse=reverse)
        else:
            items.sort(reverse=reverse)

        for index, (_val, k) in enumerate(items):
            tree.move(k, "", index)

        tree.heading(col, command=lambda: self.sort_tree_column(tree, col, not reverse))

    def on_tree_select_preview(self, event: tk.Event) -> None:
        """Handles tree selection to show file preview.

        Args:
            event: The tkinter event object.
        """
        tree = event.widget
        sel = tree.selection()
        if not sel:
            return
        full_path: pathlib.Path | None = None
        if tree == self.tree_search:
            try:
                vals = tree.item(sel[0])["values"]
                if not vals:
                    return
                # Tk coerces numeric-looking names ("123") to int, which
                # makes Path() raise TypeError; treat like a bad value.
                full_path = pathlib.Path(str(vals[0]))
            except (IndexError, ValueError, TypeError):
                logger.exception("Failed to resolve preview path from search")
                return
        elif tree == self.tree_proj:
            full_path = self.get_tree_path(sel[0])
        elif tree == self.tree_staging or tree == self.tree_fav:
            # Defensive: these trees are not bound to <<TreeviewSelect>> today,
            # but the values-based lookup must not IndexError if that changes.
            try:
                vals = tree.item(sel[0])["values"]
                if not vals:
                    return
                full_path = pathlib.Path(str(vals[0]))
            except (IndexError, ValueError, TypeError):
                logger.exception("Failed to resolve preview path from staging/fav")
                return

        if not full_path or not full_path.exists():
            return

        # Unsaved-edit guard: switching the preview target while editing
        # would silently discard the user's in-progress changes (the Web UI
        # shows a discard confirmation for the same situation).
        if self.is_editing and full_path != self.current_preview_path:
            dirty = self.preview_text.get("1.0", tk.END).rstrip("\n")
            saved = self._last_loaded_preview or ""
            if dirty != saved.rstrip("\n") and not messagebox.askyesno(
                "未保存的修改",
                "当前文件有未保存的修改。\n切换预览将丢弃这些修改，是否继续？",
            ):
                return

        self.current_preview_path = full_path
        self.is_editing = False
        self.btn_edit_save.config(text="✏️ 开启编辑")
        self.preview_frame.config(text="📄 内容预览 (只读)")

        # DT-1 fix: never read the file synchronously on the Tk main thread
        # (preview_limit_mb may allow 100MB, and arrow-keying through results
        # reads one file per selection). Show a placeholder now and read in a
        # worker; a per-selection request id discards stale completions.
        self._preview_read_seq = getattr(self, "_preview_read_seq", 0) + 1
        read_seq = self._preview_read_seq
        self.preview_text.config(state=tk.NORMAL)
        self.preview_text.delete("1.0", tk.END)
        self.btn_edit_save.config(state=tk.DISABLED)

        if full_path.is_file():
            self.preview_text.insert(tk.END, "正在读取...")
            self.preview_text.config(state=tk.DISABLED)
            self._last_loaded_preview = None
            limit = get_preview_limit(self.data_mgr)

            def run_preview_read() -> None:
                try:
                    is_binary = FileUtils.is_binary(full_path)
                    content = (
                        None
                        if is_binary
                        else FileUtils.read_text_smart(full_path, max_bytes=limit)
                    )
                    error = None
                except Exception as exc:
                    is_binary = False
                    content = None
                    error = exc
                try:
                    self.root.after(
                        0,
                        lambda: self._render_preview(
                            read_seq, full_path, is_binary, content, error
                        ),
                    )
                except Exception:
                    logger.exception("Failed to schedule preview rendering")

            threading.Thread(target=run_preview_read, daemon=True).start()
            return

        self.preview_text.insert(tk.END, f"目录: {full_path}")
        self._last_loaded_preview = None
        self.preview_text.config(state=tk.DISABLED)
        self.preview_text.see("1.0")

    def _render_preview(
        self,
        read_seq: int,
        full_path: pathlib.Path,
        is_binary: bool,
        content: str | None,
        error: Exception | None,
    ) -> None:
        """Renders an asynchronously read preview on the Tk main thread.

        Ignores completions for selections that are no longer current (the
        user arrowed to another file while this read was in flight).
        """
        if read_seq != getattr(self, "_preview_read_seq", 0):
            return
        if self.current_preview_path != full_path:
            return

        self.preview_text.config(state=tk.NORMAL)
        self.preview_text.delete("1.0", tk.END)
        if error is not None:
            self.preview_text.insert(tk.END, f"--- Error reading file: {error} ---")
            self._last_loaded_preview = None
            self.btn_edit_save.config(state=tk.DISABLED)
        elif is_binary:
            self.preview_text.insert(tk.END, "--- 二进制文件 ---")
            self._last_loaded_preview = None
            self.btn_edit_save.config(state=tk.DISABLED)
        else:
            self.preview_text.insert(tk.END, content or "")
            self._last_loaded_preview = content or ""
            self.btn_edit_save.config(state=tk.NORMAL)
        self.preview_text.config(state=tk.DISABLED)
        self.preview_text.see("1.0")

    def get_tree_path(self, node_id: str) -> pathlib.Path | None:
        """Gets the full path from a tree node.

        Args:
            node_id: The tree node identifier.

        Returns:
            The path object or None if not found.
        """
        vals = self.tree_proj.item(node_id).get("values")
        if vals:
            try:
                return pathlib.Path(str(vals[0]))
            except (ValueError, TypeError):
                return None
        return None

    def on_tree_expand(self, event: tk.Event) -> None:
        """Handles tree node expansion.

        Args:
            event: The tkinter event object.
        """
        node_id = self.tree_proj.focus()
        p = self.get_tree_path(node_id)
        if not p or not p.is_dir():
            return
        for child in self.tree_proj.get_children(node_id):
            if self.tree_proj.item(child)["text"] == "加载中...":
                self.tree_proj.delete(child)
                self.populate_tree(node_id, p)
                break

    def populate_tree(self, parent_node: str, path: pathlib.Path) -> None:
        """Populates a tree node with children.

        Args:
            parent_node: The parent tree node ID.
            path: The directory path to populate.
        """
        try:
            ex = [
                e.strip() for e in self.exclude_var.get().split() if e.strip()
            ]
            git_spec = (
                FileUtils.get_gitignore_spec(self.current_dir)
                if self.use_gitignore_var.get()
                else None
            )

            with os.scandir(path) as it:
                for entry in sorted(it, key=lambda e: (not e.is_dir(), e.name.lower())):
                    rel_path = pathlib.Path(entry.path).relative_to(self.current_dir)
                    if FileUtils.should_ignore(
                        entry.name, rel_path, ex, git_spec, entry.is_dir()
                    ):
                        continue

                    node = self.tree_proj.insert(
                        parent_node,
                        "end",
                        text=("📁 " if entry.is_dir() else "📄 ") + entry.name,
                        values=(str(pathlib.Path(entry.path).absolute()),),
                        open=False,
                    )
                    if entry.is_dir():
                        self.tree_proj.insert(node, "end", text="加载中...")
        except Exception:
            # L3: was `pass` — log so permission/FS errors during tree
            # population are diagnosable instead of silently swallowed.
            logger.exception("Failed to populate project tree")

    def copy_project_tree(self) -> None:
        """Copies the project structure to clipboard."""
        # M9: guard against no project loaded (button is always visible).
        if not self.current_dir:
            self.show_status("请先打开项目", is_error=True)
            return
        tree_text = FileUtils.generate_ascii_tree(
            self.current_dir,
            self.exclude_var.get(),
            self.use_gitignore_var.get(),
        )
        self._copy_to_clipboard(tree_text)
        self.show_status("结构已复制")

    def _schedule_staging_filter(self) -> None:
        """Debounces the staging-filter trace.

        Each keystroke would otherwise rebuild the tree with per-item stat()
        calls and possibly a synchronous config write (vanished files).
        """
        after_id = getattr(self, "_staging_filter_after_id", None)
        if after_id is not None:
            with contextlib.suppress(Exception):
                self.root.after_cancel(after_id)
        self._staging_filter_after_id = self.root.after(
            200, lambda: self.refresh_staging_ui(apply_filter=True)
        )

    def refresh_staging_ui(self, apply_filter: bool = False) -> None:
        """Refreshes the staging (file list) view.

        Args:
            apply_filter: Whether to apply the current filter.
        """
        for i in self.tree_staging.get_children():
            self.tree_staging.delete(i)

        if self.current_proj_config:
            staging_data = list(self.current_proj_config.staging_list)
            filter_text = self.staging_filter_var.get().lower() if apply_filter else ""

            pruned = False
            full_staging = []
            for p_raw in staging_data:
                p_str = PathValidator.norm_path(p_raw)
                p = pathlib.Path(p_str)

                if not p.exists():
                    pruned = True
                    continue
                full_staging.append(p_str)

                if apply_filter and filter_text and (
                    filter_text not in p.name.lower()
                    and filter_text not in p_str.lower()
                ):
                    continue

                sz = p.stat().st_size if p.is_file() else 0
                sz_str = FormatUtils.format_size(sz)
                self.tree_staging.insert(
                    "",
                    "end",
                    text=("📁 " if p.is_dir() else "📄 ") + p.name,
                    values=(p_str, sz_str),
                )

            # L4: persist pruned staging list so stale entries don't reappear
            # on the next load.
            self.staging_files = full_staging
            if pruned and full_staging != list(staging_data):
                self.current_proj_config.staging_list = full_staging
                self.data_mgr.save()

        self.update_stats()

    def remove_filtered_from_staging(self) -> None:
        """Removes filtered items from staging list."""
        filter_text = self.staging_filter_var.get().lower()
        if not filter_text:
            return

        to_remove = []
        for p_str in self.staging_files:
            p = pathlib.Path(p_str)
            if filter_text in p.name.lower() or filter_text in p_str.lower():
                to_remove.append(p_str)

        if to_remove:
            for p in to_remove:
                if p in self.staging_files:
                    self.staging_files.remove(p)

            if self.current_proj_config:
                self.current_proj_config.staging_list = list(self.staging_files)
                self.data_mgr.save()

            self.show_status(f"已从清单移除 {len(to_remove)} 个匹配项")
            self.refresh_staging_ui(apply_filter=True)

    def _add_paths_to_staging(
        self, paths: list[str], save_to_disk: bool = True
    ) -> None:
        """Adds paths to the staging list."""
        for p_raw in paths:
            p_str = PathValidator.norm_path(p_raw)
            # H2: defense-in-depth — never stage paths outside the workspace.
            if not self._is_within_project(p_str):
                logger.warning(f"Staging Skip: path outside project root: '{p_str}'")
                continue
            if p_str not in self.staging_files:
                p = pathlib.Path(p_str)
                if not p.exists():
                    logger.warning(
                        f"Staging Skip: Path does not exist on disk: '{p_str}'"
                    )
                    continue

                self.staging_files.append(p_str)
                sz = p.stat().st_size if p.is_file() else 0
                sz_str = FormatUtils.format_size(sz)
                self.tree_staging.insert(
                    "",
                    "end",
                    text=("📁 " if p.is_dir() else "📄 ") + p.name,
                    values=(p_str, sz_str),
                )

        if save_to_disk and self.current_proj_config:
            self.current_proj_config.staging_list = list(self.staging_files)
            self.data_mgr.save()

        self.update_stats()

    def add_selected_to_staging(self) -> None:
        """Adds selected search results to staging list."""
        self._add_paths_to_staging(
            [
                str(self.tree_search.item(i)["values"][0])
                for i in self.tree_search.selection()
            ]
        )

    def ctx_add_to_staging(self) -> None:
        """Adds the current context-menu selection to the staging list."""
        paths = self._get_ctx_paths()
        if not paths:
            return
        self._add_paths_to_staging([str(path) for path in paths])
        self.show_status(f"已添加 {len(paths)} 个项目到清单")

    def on_tree_double_click(self, event: tk.Event) -> None:
        """Handles double-click on tree to add path to staging.

        Args:
            event: The tkinter event object.
        """
        sel = self.tree_proj.selection()
        if not sel:
            return
        p = self.get_tree_path(sel[0])
        if p:
            self._add_paths_to_staging([str(p)])

    def clear_staging(self) -> None:
        """Clears all items from staging list."""
        self.staging_files.clear()
        for i in self.tree_staging.get_children():
            self.tree_staging.delete(i)
        if self.current_proj_config:
            self.current_proj_config.staging_list = []
            self.data_mgr.save()
        self.update_stats()

    def remove_staging_selection(self) -> None:
        """Removes selected items from staging list."""
        for i in self.tree_staging.selection():
            val = self.tree_staging.item(i)["values"][0]
            if val in self.staging_files:
                self.staging_files.remove(val)
            self.tree_staging.delete(i)

        if self.current_proj_config:
            self.current_proj_config.staging_list = list(self.staging_files)
            self.data_mgr.save()
        self.update_stats()

    def copy_all_staging_content(self) -> None:
        """Copies all staged file contents to clipboard.

        Runs the export (up to 500 files / 50MB of reads) in a background
        thread so the Tk main loop stays responsive; the clipboard copy and
        status update happen back on the main thread via ``root.after``.
        """
        prefix = None
        tpl_name = self.selected_template_var.get()
        if tpl_name != "None" and self.current_proj_config:
            prefix = self.current_proj_config.prompt_templates.get(tpl_name)

        ex_str = self.exclude_var.get()
        use_git = self.use_gitignore_var.get()
        manual_excludes = [e.strip() for e in ex_str.split() if e.strip()]

        fmt = self.export_format_var.get()
        staging_snapshot = list(self.staging_files)
        root_dir = self.current_dir

        if getattr(self, "_export_in_flight", False):
            self.show_status("导出正在进行中", is_error=True)
            return
        self._export_in_flight = True
        self.show_status("正在生成上下文...")

        def run_export() -> None:
            try:
                if fmt == "xml":
                    final_text = ContextFormatter.to_xml(
                        staging_snapshot,
                        root_dir,
                        stop_event=self._closing,
                        prompt_prefix=prefix,
                        manual_excludes=manual_excludes,
                        use_gitignore=use_git,
                    )
                else:
                    final_text = ContextFormatter.to_markdown(
                        staging_snapshot,
                        root_dir,
                        stop_event=self._closing,
                        prompt_prefix=prefix,
                        manual_excludes=manual_excludes,
                        use_gitignore=use_git,
                    )
                error = None
            except Exception as exc:
                final_text = ""
                error = exc
            try:
                self.root.after(
                    0, lambda: self._finish_export(final_text, error)
                )
            except Exception:
                logger.exception("Failed to schedule export completion")

        threading.Thread(target=run_export, daemon=True).start()

    def _finish_export(self, final_text: str, error: Exception | None) -> None:
        """Applies an asynchronous export result on the Tk main thread."""
        self._export_in_flight = False
        if error is not None:
            messagebox.showerror("错误", f"生成上下文失败: {error}")
            return
        if final_text:
            self._copy_to_clipboard(final_text)
            self.show_status("内容已复制")

    def update_group_combo(self) -> None:
        """Updates the group combo box values."""
        if not self.current_proj_config:
            return
        self.combo_groups["values"] = list(self.current_proj_config.groups.keys())

    def on_group_changed(self, event: tk.Event) -> None:
        """Handles group selection change."""
        # Persist the selected group so it survives reload (was lost before).
        if self.current_proj_config:
            self.current_proj_config.current_group = self.current_group_var.get()
            self.data_mgr.save()
        self.refresh_fav_tree()

    def refresh_fav_tree(self) -> None:
        """Refreshes the favorites tree view."""
        for i in self.tree_fav.get_children():
            self.tree_fav.delete(i)
        if not self.current_proj_config:
            return
        grp = self.current_proj_config.groups.get(self.current_group_var.get(), [])
        for ps in grp:
            p = pathlib.Path(ps)
            self.tree_fav.insert(
                "",
                "end",
                text=("📁 " if p.is_dir() else "📄 ") + p.name,
                values=(ps,),
            )

    def create_group(self) -> None:
        """Creates a new favorites group."""
        if not self.current_proj_config:
            return
        n = simpledialog.askstring("新建组", "名:")
        if n and n not in self.current_proj_config.groups:
            self.current_proj_config.groups[n] = []
            self.update_group_combo()
            self.current_group_var.set(n)
            self.data_mgr.save()

    def load_group_to_staging(self) -> None:
        """Loads the current group to staging list."""
        if not self.current_proj_config:
            return
        self._add_paths_to_staging(
            self.current_proj_config.groups.get(self.current_group_var.get(), [])
        )

    def toggle_preview_edit(self) -> None:
        """Toggles between view and edit mode for file preview."""
        if not hasattr(self, "current_preview_path") or not self.current_preview_path:
            return
        if not getattr(self, "is_editing", False):
            self.is_editing = True
            self.preview_text.config(state=tk.NORMAL)
            self.btn_edit_save.config(text="💾 保存文件")
            self.preview_frame.config(text="📄 内容预览 (编辑中)")
        else:
            try:
                content = self.preview_text.get("1.0", "end-1c")
                # H1: the save path must stay inside the workspace sandbox.
                if not self._is_within_project(self.current_preview_path):
                    logger.warning(
                        f"Save blocked: path outside project root: "
                        f"{self.current_preview_path}"
                    )
                    messagebox.showerror(
                        "安全限制", "保存目标不在当前项目根目录下，已阻止写入。"
                    )
                    return
                FileOps.save_content(str(self.current_preview_path), content)
                self.is_editing = False
                self._last_loaded_preview = content
                self.preview_text.config(state=tk.DISABLED)
                self.btn_edit_save.config(text="✏️ 开启编辑")
                self.preview_frame.config(text="📄 内容预览 (只读)")
                self.show_status("文件保存成功")
            except Exception as e:
                messagebox.showerror("错误", f"保存失败: {e}")

    def show_context_menu(self, event: tk.Event) -> None:
        """Shows the context menu at the cursor position.

        Args:
            event: The tkinter event object.
        """
        self.active_tree = event.widget
        i = self.active_tree.identify_row(event.y)
        if i:
            if i not in self.active_tree.selection():
                self.active_tree.selection_set(i)
            self.refresh_context_tools_menu()
            self.context_menu.post(event.x_root, event.y_root)

    def _get_ctx_paths(self) -> list[pathlib.Path]:
        """Gets paths from the currently active tree selection.

        Returns:
            List of selected path objects.
        """
        paths = []
        for sel_id in self.active_tree.selection():
            try:
                if self.active_tree == self.tree_proj:
                    p = self.get_tree_path(sel_id)
                else:
                    val = self.active_tree.item(sel_id)["values"]
                    p_str = val[0]
                    p = pathlib.Path(p_str)
                if p:
                    paths.append(p)
            except Exception:
                continue
        return paths

    def ctx_open_location(self) -> None:
        """Opens the location of the selected item in file explorer."""
        paths = self._get_ctx_paths()
        if paths:
            p = paths[0]
            # M4: open_path_in_os may execute the target (e.g. .exe/.bat), so
            # require it to be within the workspace.
            if not self._is_within_project(p):
                logger.warning(f"Open-location blocked (outside project): {p}")
                return
            FileUtils.open_path_in_os(p.parent if p.is_file() else p)

    def ctx_open_file(self) -> None:
        """Opens the selected file with the default application."""
        paths = self._get_ctx_paths()
        for p in paths:
            # M4: opening a file can execute it; confine to the workspace.
            if not self._is_within_project(p):
                logger.warning(f"Open-file blocked (outside project): {p}")
                continue
            if p.is_file():
                FileUtils.open_path_in_os(p)

    def ctx_copy_file_to_os(self) -> None:
        """Copies the selected file(s) to OS clipboard."""
        paths = self._get_ctx_paths()
        if not paths:
            return

        try:
            if sys.platform == "win32":
                cmd = [
                    "powershell",
                    "-NoProfile",
                    "-Command",
                    "Set-Clipboard -Path $args",
                ]
                subprocess.run(cmd + [str(p) for p in paths], check=True)
            elif sys.platform == "darwin":
                safe_paths = [str(p).replace("\\", "\\\\").replace('"', '\\"') for p in paths]
                path_list = ",".join(
                    [f'POSIX file "{sp}"' for sp in safe_paths]
                )
                script = f'tell app "Finder" to set the clipboard to {{{path_list}}}'
                subprocess.run(["osascript", "-e", script], check=True)
            else:
                path_str = "\n".join([str(p) for p in paths])
                self._copy_to_clipboard(path_str)
                messagebox.showinfo("提示", "Linux 下已将文件路径复制到剪切板。")
                return

            self.lbl_status.config(text=f"已将 {len(paths)} 个项目复制到系统剪切板")
        except Exception as e:
            messagebox.showerror("错误", f"复制失败: {e}")

    def ctx_collect_paths(self) -> None:
        """Opens the advanced path collection dialog."""
        paths = self._get_ctx_paths()
        if not paths:
            return
        self._show_path_collection_dialog(paths)

    def on_copy_staged_paths(self) -> None:
        """Copies staged file paths to clipboard.

        Uses the full staging list, not the (possibly filtered) tree view:
        a user with an active filter still expects every staged path.
        """
        source = self.staging_files if self.staging_files else [
            self.tree_staging.set(item, "path")
            for item in self.tree_staging.get_children()
        ]
        paths = [pathlib.Path(p_str) for p_str in source]
        if not paths:
            return
        self._show_path_collection_dialog(paths)

    def _show_path_collection_dialog(self, paths: list[pathlib.Path]) -> None:
        """Shows the path collection and formatting dialog.

        Args:
            paths: List of paths to format.
        """
        from file_cortex_core.gui.path_collection import PathCollectionDialog

        profiles = {}
        if self.current_proj_config:
            profiles = self.current_proj_config.collection_profiles

        dialog = PathCollectionDialog(
            self.root,
            paths,
            self.current_dir,
            profiles,
            status_callback=lambda count: self.lbl_status.config(
                text=f"已成功搜集 {count} 条路径"
            ),
        )
        self.root.wait_window(dialog)

    def ctx_copy_path_to_clipboard(self) -> None:
        """Copies the selected path(s) to clipboard."""
        paths = self._get_ctx_paths()
        if not paths:
            return
        path_str = "\n".join([str(p) for p in paths])
        self._copy_to_clipboard(path_str)
        self.lbl_status.config(text=f"已复制 {len(paths)} 个路径到剪切板")

    def ctx_rename_file(self) -> None:
        """Opens rename dialog for selected file(s)."""
        paths = self._get_ctx_paths()
        if not paths:
            return
        if len(paths) > 1:
            if BatchRenameWindow is None:
                messagebox.showerror("错误", "批量重命名组件不可用。")
                return
            BatchRenameWindow(
                self.root,
                self.current_dir,
                paths,
                callback=lambda: self.load_project(str(self.current_dir)),
            )
            return

        p = paths[0]
        new_name = simpledialog.askstring(
            "📝 重命名", "输入新文件名:", initialvalue=p.name
        )
        if new_name and new_name != p.name:
            try:
                # M5: boundary-check the source path, consistent with
                # delete/move.
                if (
                    not self._is_within_project(p)
                    or PathValidator.norm_path(str(p))
                    == PathValidator.norm_path(str(self.current_dir))
                ):
                    messagebox.showerror(
                        "安全限制", "目标路径不在当前项目根目录下或为项目根目录本身。"
                    )
                    return
                FileOps.rename_file(str(p), new_name)
                self.load_project(str(self.current_dir))
            except Exception as e:
                messagebox.showerror("错误", str(e))

    def ctx_delete_file(self) -> None:
        """Deletes the selected file(s)."""
        paths = self._get_ctx_paths()
        if not paths:
            return
        msg = (
            f"确定要永久删除这 {len(paths)} 个项目吗？"
            if len(paths) > 1
            else f"确定要永久删除:\n{paths[0].name} ?"
        )
        if messagebox.askyesno("确认批量删除", msg):
            try:
                for p in paths:
                    if (
                        not PathValidator.is_safe(str(p), str(self.current_dir))
                        or PathValidator.norm_path(str(p))
                        == PathValidator.norm_path(str(self.current_dir))
                    ):
                        logger.warning(f"Blocking unsafe desktop delete: {p}")
                        continue
                    FileOps.delete_file(str(p))
                self.load_project(str(self.current_dir))
            except Exception as e:
                messagebox.showerror("错误", f"删除中断: {str(e)}")

    def ctx_move_file(self) -> None:
        """Moves the selected file(s) to another directory."""
        paths = self._get_ctx_paths()
        if not paths:
            return
        default_dir = str(paths[0].parent)
        dst_dir = filedialog.askdirectory(
            title=f"将 {len(paths)} 个项目移动至...", initialdir=default_dir
        )
        if dst_dir:
            try:
                for p in paths:
                    if (
                        not PathValidator.is_safe(str(p), str(self.current_dir))
                        or PathValidator.norm_path(str(p))
                        == PathValidator.norm_path(str(self.current_dir))
                    ):
                        continue
                    if not PathValidator.is_safe(dst_dir, str(self.current_dir)):
                        messagebox.showerror(
                            "错误", "目标路径不在项目根目录下，禁止跨项目移动。"
                        )
                        return

                    if str(p.parent) != dst_dir:
                        FileOps.move_file(str(p), dst_dir)
                self.load_project(str(self.current_dir))
            except Exception as e:
                messagebox.showerror("错误", f"移动中断: {str(e)}")

    def ctx_add_to_favorites(self) -> None:
        """Adds selected items to favorites group."""
        paths = self._get_ctx_paths()
        if not paths:
            return
        # M8: never create a blank-named group (current_group_var may be empty
        # before the combo is populated); fall back to a sane default.
        group = self.current_group_var.get() or "Default"
        safe_paths = [str(p) for p in paths if self._is_within_project(p)]
        if not safe_paths:
            return
        self.data_mgr.add_to_group(
            str(self.current_dir), group, safe_paths
        )
        if self.current_proj_config:
            self.current_proj_config.current_group = group
        self.data_mgr.save()
        self.refresh_fav_tree()
        self.lbl_status.config(text=f"已将 {len(safe_paths)} 个项目添加至收藏组: {group}")

    def _init_menu(self) -> None:
        """Initializes the application menu bar."""
        self.menubar = tk.Menu(self.root)
        self.root.config(menu=self.menubar)

        file_menu = tk.Menu(self.menubar, tearoff=0)
        self.menubar.add_cascade(label="文件 (File)", menu=file_menu)
        file_menu.add_command(label="📁 浏览工作区...", command=self.on_browse)

        self.recent_menu = tk.Menu(file_menu, tearoff=0)
        file_menu.add_cascade(label="最近打开", menu=self.recent_menu)

        self.pinned_menu = tk.Menu(file_menu, tearoff=0)
        file_menu.add_cascade(label="置顶工作区", menu=self.pinned_menu)

        file_menu.add_separator()
        file_menu.add_command(label="退出", command=self.on_close_window)
        self._update_history_menus()

    def _update_history_menus(self) -> None:
        """Updates the recent and pinned workspace menus."""
        try:
            self.recent_menu.delete(0, tk.END)
            self.pinned_menu.delete(0, tk.END)
            summary = self.data_mgr.get_workspaces_summary()

            for item in summary["recent"]:
                self.recent_menu.add_command(
                    label=item["name"],
                    command=lambda p=item["path"]: self.on_browse(p),
                )

            for item in summary["pinned"]:
                self.pinned_menu.add_command(
                    label=item["name"],
                    command=lambda p=item["path"]: self.on_browse(p),
                )
        except Exception:
            # L3: was `pass` — log menu-build failures instead of hiding them.
            logger.exception("Failed to update history menus")

    def on_toggle_pin(self) -> None:
        """Toggles the pin status of the current project."""
        if not self.current_dir:
            return
        is_pinned = self.data_mgr.toggle_pinned(str(self.current_dir))
        self._update_pin_button()
        self._update_history_menus()
        self.lbl_status.config(text="已置顶工作区" if is_pinned else "已取消置顶工作区")

    def _update_pin_button(self) -> None:
        """Updates the pin button appearance."""
        if not self.current_dir:
            self.btn_pin.config(text="☆")
            return
        is_pinned = PathValidator.norm_path(
            str(self.current_dir)
        ) in self.data_mgr.config.pinned_projects
        self.btn_pin.config(text="⭐" if is_pinned else "☆")

    def open_duplicate_finder(self) -> None:
        """Opens the duplicate file finder window."""
        if not self.current_dir:
            messagebox.showwarning("提示", "请先打开一个项目目录。")
            return
        # L7: keep a reference so the Toplevel (and its DuplicateWorker) is
        # not garbage-collected while still running.
        self._dup_finder_win = DuplicateFinderWindow(
            self.root,
            self.data_mgr,
            self.current_dir,
            self.exclude_var.get(),
            self.use_gitignore_var.get(),
        )

    def on_close_window(self) -> None:
        """Handles the main window close (WM_DELETE_WINDOW).

        L6: signals the search thread to stop, then destroys the root so all
        child Toplevels and daemon workers are released cleanly.
        """
        with contextlib.suppress(Exception):
            self.stop_event.set()
            self._closing.set()
        with contextlib.suppress(Exception):
            self.root.destroy()


def main() -> None:
    """Launches the desktop GUI application."""
    root = tk.Tk()
    app = FileCortexApp(root)  # noqa: F841
    # L6: install a close handler so window-close stops the search thread and
    # destroys the root (cleaner than relying solely on root.quit()).
    root.protocol("WM_DELETE_WINDOW", app.on_close_window)
    root.mainloop()


if __name__ == "__main__":
    main()
