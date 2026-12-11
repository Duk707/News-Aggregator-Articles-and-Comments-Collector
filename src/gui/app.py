"""
Desktop Application GUI for Adaptive News Article and Comment Collector.
Built with standard Tkinter / ttk for cross-platform local desktop execution.
Uses worker threads and queue polling to ensure UI responsiveness.
"""
import os
from collections import Counter
from pathlib import Path
from uuid import uuid4
import sys
import queue
import threading
import subprocess
import webbrowser
from datetime import datetime, timezone
import tkinter as tk
from tkinter import ttk, messagebox, filedialog, scrolledtext, simpledialog
from typing import List, Dict, Any, Optional

from src.config import CollectorConfig
from src.browser import BrowserManager
from src.collectors.batch import BatchCollector
from src.collectors.history import CollectionHistory, export_collection
from src.collectors.identity import ArticleIdentity, IdentityIndex, IdentityRecord
from src.models.summary import CollectionSummary
from src.models.extraction import ExtractionResult
from src.models.discovery_provenance import InputProvenance
from src.discovery.search import CandidateDiscoverer
from src.discovery.models import CandidateArticle
from src.gui.validation import (
    parse_url_input,
    validate_gui_config,
    format_result_log_line,
    format_article_table_row,
    format_article_detail_text
)
from src.integrations.supabase import (
    SupabaseMapper,
    SupabaseCSVExporter,
    SupabaseStagingDataset,
    SupabaseArticleRow,
    SupabaseCommentRow,
    SupabaseClient,
    SupabaseUploader,
    SupabaseUrlChecker
)
from src.integrations.supabase.config import load_supabase_config
from src.gui.supabase_preview import (
    SUPABASE_ARTICLE_COLUMNS,
    SUPABASE_COMMENT_COLUMNS,
    format_supabase_article_tree_row,
    format_supabase_comment_tree_row,
    format_supabase_article_detail,
    format_supabase_comment_detail
)
from src.gui.supabase_upload import SupabaseUploadDialog, SupabaseUploadSummaryDialog


class ResizablePanel(ttk.LabelFrame):
    """
    A resizable container panel featuring a visible bottom-right two-axis drag grip handle.
    Supports independent horizontal, vertical, and diagonal resizing with minsize enforcement
    and double-click reset to automatic responsive behavior.
    """

    def __init__(
        self,
        parent,
        text: str = "",
        min_width: int = 200,
        min_height: int = 60,
        on_resize_callback=None,
        **kwargs
    ):
        super().__init__(parent, text=text, padding="4", **kwargs)
        self.min_width = min_width
        self.min_height = min_height
        self.on_resize_callback = on_resize_callback

        self.user_req_width: Optional[int] = None
        self.user_req_height: Optional[int] = None

        self._initial_fill: Optional[str] = None
        self._initial_expand: Optional[bool] = None

        self._start_x = 0
        self._start_y = 0
        self._start_w = 0
        self._start_h = 0

        # Bottom Grip Container Frame (right-aligned) - PACKED FIRST
        # Reserving bottom footprint first prevents child content in content_frame from clipping the corner grip
        self.grip_container = ttk.Frame(self)
        self.grip_container.pack(fill=tk.X, side=tk.BOTTOM, anchor=tk.SE)

        # Bottom-Right Corner Drag Grip Handle
        self.grip = ttk.Label(
            self.grip_container,
            text="◢",
            font=("Segoe UI", 9, "bold"),
            foreground="#666666",
            cursor="size_nw_se"
        )
        self.grip.pack(side=tk.RIGHT, anchor=tk.SE, padx=(0, 2), pady=(0, 2))

        # Inner Content Frame where child controls reside - PACKED SECOND
        self.content_frame = ttk.Frame(self)
        self.content_frame.pack(fill=tk.BOTH, expand=True)

        self.grip.bind("<ButtonPress-1>", self._on_grip_press)
        self.grip.bind("<B1-Motion>", self._on_grip_drag)
        self.grip.bind("<ButtonRelease-1>", self._on_grip_release)
        self.grip.bind("<Double-Button-1>", self._on_grip_double_click)

    def get_effective_width(self) -> int:
        if self.user_req_width is not None:
            return self.user_req_width
        return self.min_width

    def get_effective_height(self) -> int:
        if self.user_req_height is not None:
            return self.user_req_height
        return self.min_height

    def update_auto_width(self, container_w: int):
        if self.user_req_width is None:
            target_w = max(self.min_width, container_w)
            self._apply_panel_geometry(auto_w=target_w)

    def _apply_panel_geometry(self, auto_w: Optional[int] = None):
        if self._initial_fill is None:
            try:
                pinfo = self.pack_info()
                self._initial_fill = pinfo.get("fill", "none")
                raw_exp = pinfo.get("expand", False)
                if isinstance(raw_exp, str):
                    self._initial_expand = (raw_exp.lower() in ("1", "true", "yes"))
                else:
                    self._initial_expand = bool(raw_exp)
            except tk.TclError:
                pass

        target_w = self.user_req_width if self.user_req_width is not None else auto_w

        if self.user_req_width is not None and self.user_req_height is not None:
            self.config(width=self.user_req_width, height=self.user_req_height)
            self.pack_propagate(False)
            if self._initial_fill is not None:
                self.pack_configure(fill=tk.NONE, expand=False)
        elif self.user_req_width is not None:
            self.config(width=self.user_req_width)
            self.pack_propagate(False)
            if self._initial_fill is not None:
                self.pack_configure(fill=tk.Y, expand=False)
        elif self.user_req_height is not None:
            self.config(height=self.user_req_height)
            self.pack_propagate(False)
            if self._initial_fill is not None:
                self.pack_configure(fill=tk.X, expand=False)
        elif auto_w is not None:
            self.config(width=auto_w)
            self.pack_propagate(True)
            if self._initial_fill is not None:
                self.pack_configure(fill=self._initial_fill, expand=self._initial_expand)
        else:
            self.config(width=0, height=0)
            self.pack_propagate(True)
            if self._initial_fill is not None:
                self.pack_configure(fill=self._initial_fill, expand=self._initial_expand)

    def _on_grip_press(self, event):
        self._start_x = event.x_root
        self._start_y = event.y_root
        self._start_w = self.winfo_width()
        self._start_h = self.winfo_height()

    def _on_grip_drag(self, event):
        dx = event.x_root - self._start_x
        dy = event.y_root - self._start_y

        if abs(dx) > 2:
            new_w = max(self.min_width, self._start_w + dx)
            self.user_req_width = new_w

        if abs(dy) > 2:
            new_h = max(self.min_height, self._start_h + dy)
            self.user_req_height = new_h

        self._apply_panel_geometry()

        if self.on_resize_callback:
            self.on_resize_callback()

    def _on_grip_release(self, event):
        if self.on_resize_callback:
            self.on_resize_callback()

    def _on_grip_double_click(self, event):
        self.user_req_width = None
        self.user_req_height = None
        self.pack_propagate(True)
        self.config(width=0, height=0)
        if self.on_resize_callback:
            self.on_resize_callback()


class CollectionApp:
    """
    Main Tkinter application window for the News Article and Comment Collector.
    """

    DEFAULT_OUTPUT_DIR = "data/output"
    DEFAULT_INPUT_FILE = "data/input/urls.txt"

    def __init__(self, root: tk.Tk, *, recollection=None):
        self.root = root
        self.root.title("Adaptive News Article & Comment Collector")
        self.root.geometry("920x720")
        self.root.minsize(720, 500)

        self.queue: queue.Queue = queue.Queue()
        self.is_collecting = False
        self.is_uploading = False
        self.collection_cancel = threading.Event()
        self.current_output_files = {}
        self.worker_thread: Optional[threading.Thread] = None
        self.current_results: List[ExtractionResult] = []
        self.current_staging_dataset: Optional[SupabaseStagingDataset] = None
        self.resizable_panels: List[ResizablePanel] = []
        self.input_provenance: dict[str, InputProvenance] = {}
        self.recollection = recollection
        if recollection is not None:
            self.DEFAULT_OUTPUT_DIR = str(recollection.output_root)
            self.root.title("Allowlisted Metadata Recollection")

        self._create_widgets()
        if recollection is not None:
            self.chk_collection_db.state(["disabled"])
            self.var_check_collection_db.set(True)
            self.url_text.insert("1.0", "\n".join(recollection.inputs))
            self.input_provenance.update(recollection.inputs)
            self._append_log(f"Recollection scope: {len(recollection.inputs)} URLs, from {recollection.source_export}")
            self._append_log(f"Isolated output: {recollection.output_root}. Supabase verification required.")
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

    def _update_workspace_geometry(self):
        """Updates canvas window dimensions and scrollregion based on viewport and requested panel sizes."""
        if not hasattr(self, "main_canvas") or not hasattr(self, "main_frame"):
            return

        self.root.update_idletasks()

        viewport_w = self.main_canvas.winfo_width()
        viewport_h = self.main_canvas.winfo_height()

        if viewport_w <= 1 or viewport_h <= 1:
            return

        # ---------------------------------------------------------------------
        # Application-level Section 3 (panel_results) nested propagation
        # ---------------------------------------------------------------------
        nested_req_w = 0
        nested_req_h = 0

        if hasattr(self, "panel_results") and hasattr(self, "panel_tree") and hasattr(self, "panel_detail"):
            # Measure actual Tkinter geometry overhead if widgets are rendered, else use minimal structural bounds
            overhead_w = 28
            if self.panel_results.winfo_width() > 1 and hasattr(self, "notebook") and self.notebook.winfo_width() > 1:
                measured_w_diff = self.panel_results.winfo_width() - self.notebook.winfo_width()
                if measured_w_diff > 0:
                    overhead_w = max(24, measured_w_diff + 12)

            overhead_h = 70
            if (
                self.panel_results.winfo_height() > 1
                and self.panel_tree.winfo_height() > 1
                and self.panel_detail.winfo_height() > 1
            ):
                measured_h_diff = self.panel_results.winfo_height() - (self.panel_tree.winfo_height() + self.panel_detail.winfo_height())
                if measured_h_diff > 0:
                    overhead_h = max(50, measured_h_diff)

            # Compute nested width requirement if panel_tree or panel_detail has a manual width set
            if self.panel_tree.user_req_width is not None or self.panel_detail.user_req_width is not None:
                widest_child = max(self.panel_tree.get_effective_width(), self.panel_detail.get_effective_width())
                nested_req_w = widest_child + overhead_w

            # Compute nested height requirement if panel_tree or panel_detail has a manual height set
            if self.panel_tree.user_req_height is not None or self.panel_detail.user_req_height is not None:
                stacked_children = self.panel_tree.get_effective_height() + self.panel_detail.get_effective_height()
                nested_req_h = stacked_children + overhead_h

            # Determine rendered dimensions for panel_results:
            # Explicit user outer manual size takes precedence unless cleared by a newer nested panel drag.
            if self.panel_results.user_req_width is not None:
                sec3_rendered_w = max(self.panel_results.user_req_width, self.panel_results.min_width)
            else:
                sec3_rendered_w = max(self.panel_results.min_width, nested_req_w)

            if self.panel_results.user_req_height is not None:
                sec3_rendered_h = max(self.panel_results.user_req_height, self.panel_results.min_height)
            else:
                sec3_rendered_h = max(self.panel_results.min_height, nested_req_h)

            # Apply rendered dimensions to panel_results
            if sec3_rendered_w > self.panel_results.min_width or self.panel_results.user_req_width is not None:
                self.panel_results.config(width=sec3_rendered_w)
                self.panel_results.pack_propagate(False)

            if sec3_rendered_h > self.panel_results.min_height or self.panel_results.user_req_height is not None:
                self.panel_results.config(height=sec3_rendered_h)
                self.panel_results.pack_propagate(False)
            elif self.panel_results.user_req_width is None and nested_req_w == 0 and nested_req_h == 0:
                # Restore automatic propagation if neither manual nor nested height is required
                self.panel_results.pack_propagate(True)
                self.panel_results.config(height=0)

        # ---------------------------------------------------------------------
        # Workspace Canvas Scrollregion & Window Geometry
        # ---------------------------------------------------------------------
        # Calculate rendered workspace width based on explicit panel requests and baseline bounds
        baseline_w = min(896, max(680, viewport_w - 4))
        workspace_w = baseline_w
        for panel in getattr(self, "resizable_panels", []):
            req_w = panel.get_effective_width()
            if req_w > workspace_w:
                workspace_w = req_w

        if nested_req_w > workspace_w:
            workspace_w = nested_req_w

        # Update automatic top-level panels to match workspace width
        for panel in [self.panel_input, self.panel_config, self.panel_results, self.panel_output]:
            if panel.user_req_width is None and (panel != self.panel_results or nested_req_w == 0):
                panel.update_auto_width(workspace_w - 12)

        total_content_h = max(self.main_frame.winfo_reqheight(), viewport_h - 4)

        # Position canvas_window: center if viewport_w > workspace_w, else left-anchor at 0
        if viewport_w > workspace_w + 4:
            x_offset = (viewport_w - workspace_w) // 2
        else:
            x_offset = 0

        self.main_canvas.coords(self.canvas_window, x_offset, 0)
        self.main_canvas.itemconfig(self.canvas_window, width=workspace_w, height=total_content_h)
        self.main_canvas.configure(scrollregion=self.main_canvas.bbox("all"))

    def _on_outer_panel_resize(self):
        self._update_workspace_geometry()

    def _on_tree_panel_resize(self):
        if hasattr(self, "panel_tree") and hasattr(self, "panel_results"):
            if self.panel_tree.user_req_width is not None:
                self.panel_results.user_req_width = None
            if self.panel_tree.user_req_height is not None:
                self.panel_results.user_req_height = None
        self._update_workspace_geometry()

    def _on_detail_panel_resize(self):
        if hasattr(self, "panel_detail") and hasattr(self, "panel_results"):
            if self.panel_detail.user_req_width is not None:
                self.panel_results.user_req_width = None
            if self.panel_detail.user_req_height is not None:
                self.panel_results.user_req_height = None
        self._update_workspace_geometry()

    def _on_supabase_articles_tree_resize(self):
        if hasattr(self, "panel_supabase_articles_tree") and hasattr(self, "panel_results"):
            if self.panel_supabase_articles_tree.user_req_width is not None:
                self.panel_results.user_req_width = None
            if self.panel_supabase_articles_tree.user_req_height is not None:
                self.panel_results.user_req_height = None
        self._update_workspace_geometry()

    def _on_supabase_article_detail_resize(self):
        if hasattr(self, "panel_supabase_article_detail") and hasattr(self, "panel_results"):
            if self.panel_supabase_article_detail.user_req_width is not None:
                self.panel_results.user_req_width = None
            if self.panel_supabase_article_detail.user_req_height is not None:
                self.panel_results.user_req_height = None
        self._update_workspace_geometry()

    def _on_supabase_comments_tree_resize(self):
        if hasattr(self, "panel_supabase_comments_tree") and hasattr(self, "panel_results"):
            if self.panel_supabase_comments_tree.user_req_width is not None:
                self.panel_results.user_req_width = None
            if self.panel_supabase_comments_tree.user_req_height is not None:
                self.panel_results.user_req_height = None
        self._update_workspace_geometry()

    def _on_supabase_comment_detail_resize(self):
        if hasattr(self, "panel_supabase_comment_detail") and hasattr(self, "panel_results"):
            if self.panel_supabase_comment_detail.user_req_width is not None:
                self.panel_results.user_req_width = None
            if self.panel_supabase_comment_detail.user_req_height is not None:
                self.panel_results.user_req_height = None
        self._update_workspace_geometry()

    def _create_widgets(self):
        """Constructs and lays out the application GUI components using Tkinter & TTK."""
        # Main Outer Container with Vertical & Horizontal Scrollbars
        outer_frame = ttk.Frame(self.root)
        outer_frame.pack(fill=tk.BOTH, expand=True)

        self.main_canvas = tk.Canvas(outer_frame, highlightthickness=0)
        self.v_scrollbar = ttk.Scrollbar(outer_frame, orient=tk.VERTICAL, command=self.main_canvas.yview)
        self.h_scrollbar = ttk.Scrollbar(outer_frame, orient=tk.HORIZONTAL, command=self.main_canvas.xview)
        self.main_canvas.configure(yscrollcommand=self.v_scrollbar.set, xscrollcommand=self.h_scrollbar.set)

        self.h_scrollbar.pack(side=tk.BOTTOM, fill=tk.X)
        self.v_scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        self.main_canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        # Scrollable content frame inside canvas
        self.main_frame = ttk.Frame(self.main_canvas, padding="8")
        self.canvas_window = self.main_canvas.create_window((0, 0), window=self.main_frame, anchor="nw")

        def _on_canvas_configure(event):
            self._update_workspace_geometry()

        def _on_frame_configure(event):
            self.main_canvas.configure(scrollregion=self.main_canvas.bbox("all"))

        self.main_canvas.bind("<Configure>", _on_canvas_configure)
        self.main_frame.bind("<Configure>", _on_frame_configure)

        def _on_mousewheel(event):
            if event.delta:
                self.main_canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")

        self.main_canvas.bind_all("<MouseWheel>", _on_mousewheel, add="+")

        # ---------------------------------------------------------------------
        # Section 1: Article URLs Input Panel
        # ---------------------------------------------------------------------
        self.panel_input = ResizablePanel(
            self.main_frame,
            text=" 1. Article URLs Input ",
            min_width=340,
            min_height=80,
            on_resize_callback=self._update_workspace_geometry
        )
        self.panel_input.pack(side=tk.TOP, anchor=tk.NW, expand=False, pady=(0, 6))

        input_toolbar = ttk.Frame(self.panel_input.content_frame)
        input_toolbar.pack(fill=tk.X, expand=False, pady=(0, 4))

        lbl_input_prompt = ttk.Label(input_toolbar, text="Enter or paste article URLs (one per line):")
        lbl_input_prompt.pack(side=tk.LEFT, anchor=tk.W)

        btn_discover = ttk.Button(
            input_toolbar,
            text="Discover Candidates...",
            command=self._on_discover_candidates_clicked
        )
        btn_discover.pack(side=tk.RIGHT, padx=(4, 0))
        if self.recollection is not None:
            btn_discover.state(["disabled"])

        btn_load_file = ttk.Button(
            input_toolbar,
            text="Load from File...",
            command=self._on_load_file_clicked
        )
        btn_load_file.pack(side=tk.RIGHT, padx=(4, 0))
        if self.recollection is not None:
            btn_load_file.state(["disabled"])

        btn_clear_urls = ttk.Button(
            input_toolbar,
            text="Clear",
            command=self._on_clear_urls_clicked
        )
        btn_clear_urls.pack(side=tk.RIGHT)
        ttk.Button(input_toolbar, text="Assign Keyword...", command=self._on_assign_keyword).pack(side=tk.RIGHT, padx=(4, 4))

        self.url_text = scrolledtext.ScrolledText(
            self.panel_input.content_frame,
            height=2,
            wrap=tk.WORD,
            font=("Consolas", 10)
        )
        self.url_text.pack(fill=tk.BOTH, expand=True)
        self.url_text.bind("<<Modified>>", self._on_url_text_modified)

        # ---------------------------------------------------------------------
        # Section 2: Collection Parameters & Operational Controls Panel
        # ---------------------------------------------------------------------
        self.panel_config = ResizablePanel(
            self.main_frame,
            text=" 2. Collection Parameters & Operational Controls ",
            min_width=460,
            min_height=90,
            on_resize_callback=self._update_workspace_geometry
        )
        self.panel_config.pack(side=tk.TOP, anchor=tk.NW, expand=False, pady=(0, 6))

        cfg_grid = ttk.Frame(self.panel_config.content_frame)
        cfg_grid.pack(fill=tk.X, expand=True)

        # Delay
        ttk.Label(cfg_grid, text="Inter-Article Delay (sec):").grid(row=0, column=0, sticky=tk.W, padx=(0, 4))
        self.ent_delay = ttk.Entry(cfg_grid, width=10)
        self.ent_delay.insert(0, "2.0")
        self.ent_delay.grid(row=0, column=1, sticky=tk.W, padx=(0, 16))

        # Max Articles
        ttk.Label(cfg_grid, text="Max Articles (limit):").grid(row=0, column=2, sticky=tk.W, padx=(0, 4))
        self.ent_max_articles = ttk.Entry(cfg_grid, width=10)
        self.ent_max_articles.insert(0, "50")
        self.ent_max_articles.grid(row=0, column=3, sticky=tk.W, padx=(0, 16))

        # Max Comments
        ttk.Label(cfg_grid, text="Max Comments / Article:").grid(row=0, column=4, sticky=tk.W, padx=(0, 4))
        self.ent_max_comments = ttk.Entry(cfg_grid, width=10)
        self.ent_max_comments.insert(0, "50")
        self.ent_max_comments.grid(row=0, column=5, sticky=tk.W)

        # Navigation Timeout
        ttk.Label(cfg_grid, text="Navigation Timeout (sec):").grid(row=1, column=0, sticky=tk.W, padx=(0, 4))
        self.ent_timeout = ttk.Entry(cfg_grid, width=10)
        self.ent_timeout.insert(0, "30")
        self.ent_timeout.grid(row=1, column=1, sticky=tk.W, padx=(0, 16))

        # Topic / Research Label (User-editable, optional, blank by default)
        ttk.Label(cfg_grid, text="Topic / Research Label:").grid(row=1, column=2, sticky=tk.W, padx=(0, 4))
        self.ent_topic = ttk.Entry(cfg_grid, width=32)
        self.ent_topic.grid(row=1, column=3, columnspan=3, sticky=tk.W)

        try:
            configured = load_supabase_config().is_configured()
        except Exception:
            configured = False
        self.var_check_collection_db = tk.BooleanVar(value=configured)
        self.var_retry_incomplete = tk.BooleanVar(value=False)
        self.chk_collection_db = ttk.Checkbutton(cfg_grid, text="Verify collection against Supabase (read-only)",
                                                 variable=self.var_check_collection_db)
        self.chk_collection_db.grid(row=2, column=0, columnspan=4, sticky="w", pady=(2, 0))
        ttk.Checkbutton(cfg_grid, text="Retry incomplete local collections",
                        variable=self.var_retry_incomplete).grid(row=2, column=4, columnspan=2, sticky="w")

        # Execution Control & Progress Indicator row
        control_frame = ttk.Frame(self.panel_config.content_frame, padding="4")
        control_frame.pack(fill=tk.X, expand=False, pady=(4, 0))

        self.btn_start = ttk.Button(
            control_frame,
            text="Start Collection",
            command=self.on_start_clicked
        )
        self.btn_start.pack(side=tk.LEFT, padx=(0, 10))
        self.btn_cancel_collection = ttk.Button(control_frame, text="Cancel", state=tk.DISABLED,
                                                command=self.collection_cancel.set)
        self.btn_cancel_collection.pack(side=tk.LEFT, padx=(0, 10))

        self.lbl_status = ttk.Label(control_frame, text="Status: Ready to collect", font=("Segoe UI", 9, "italic"))
        self.lbl_status.pack(side=tk.LEFT, fill=tk.X, expand=True)

        self.progress_bar = ttk.Progressbar(control_frame, mode="determinate", length=200)
        self.progress_bar.pack(side=tk.RIGHT)

        # ---------------------------------------------------------------------
        # Section 3: Progress Logs & Collection Summary Panel
        # ---------------------------------------------------------------------
        self.panel_results = ResizablePanel(
            self.main_frame,
            text=" 3. Progress Logs & Collection Summary ",
            min_width=480,
            min_height=180,
            on_resize_callback=self._on_outer_panel_resize
        )
        self.panel_results.pack(side=tk.TOP, anchor=tk.NW, expand=False, pady=(0, 6))

        self.notebook = ttk.Notebook(self.panel_results.content_frame)
        self.notebook.pack(fill=tk.BOTH, expand=True)
        self.notebook.bind("<<NotebookTabChanged>>", lambda e: self._update_workspace_geometry())

        # Tab 1: Real-time Logs
        tab_logs = ttk.Frame(self.notebook)
        self.notebook.add(tab_logs, text=" Execution Progress Log ")

        self.log_text = scrolledtext.ScrolledText(
            tab_logs,
            height=4,
            wrap=tk.WORD,
            font=("Consolas", 9),
            state=tk.DISABLED
        )
        self.log_text.pack(fill=tk.BOTH, expand=True)

        # Tab 2: Research Article Results Table & Inspection
        tab_research = ttk.Frame(self.notebook)
        self.notebook.add(tab_research, text=" Research Article Results ")

        self.panel_tree = ResizablePanel(
            tab_research,
            text=" Research Article Results Table ",
            min_width=440,
            min_height=80,
            on_resize_callback=self._on_tree_panel_resize
        )
        self.panel_tree.pack(side=tk.TOP, anchor=tk.NW, fill=tk.BOTH, expand=True, pady=(0, 4))

        columns = ("platform", "title", "publisher", "pub_date", "art_status", "comment_status", "reported", "collected", "method")
        self.results_tree = ttk.Treeview(
            self.panel_tree.content_frame,
            columns=columns,
            show="headings",
            selectmode="browse",
            height=3
        )

        col_configs = [
            ("platform", "Platform", 75),
            ("title", "Title", 210),
            ("publisher", "Publisher", 95),
            ("pub_date", "Pub Date", 115),
            ("art_status", "Article Status", 95),
            ("comment_status", "Comment Status", 110),
            ("reported", "Reported", 65),
            ("collected", "Collected", 65),
            ("method", "Method / Note", 130)
        ]
        for col_id, col_name, col_width in col_configs:
            self.results_tree.heading(col_id, text=col_name)
            self.results_tree.column(col_id, width=col_width, minwidth=40, stretch=True)

        v_scroll = ttk.Scrollbar(self.panel_tree.content_frame, orient=tk.VERTICAL, command=self.results_tree.yview)
        h_scroll = ttk.Scrollbar(self.panel_tree.content_frame, orient=tk.HORIZONTAL, command=self.results_tree.xview)
        self.results_tree.configure(yscrollcommand=v_scroll.set, xscrollcommand=h_scroll.set)

        v_scroll.pack(side=tk.RIGHT, fill=tk.Y)
        h_scroll.pack(side=tk.BOTTOM, fill=tk.X)
        self.results_tree.pack(fill=tk.BOTH, expand=True)

        self.results_tree.bind("<<TreeviewSelect>>", self._on_tree_selection_changed)

        # Inspection Detail Panel inside Tab 2
        self.panel_detail = ResizablePanel(
            tab_research,
            text=" Selected Article Inspection Panel ",
            min_width=440,
            min_height=60,
            on_resize_callback=self._on_detail_panel_resize
        )
        self.panel_detail.pack(side=tk.TOP, anchor=tk.NW, fill=tk.BOTH, expand=True)

        self.detail_text = scrolledtext.ScrolledText(
            self.panel_detail.content_frame,
            height=2,
            wrap=tk.WORD,
            font=("Consolas", 9),
            state=tk.DISABLED
        )
        self.detail_text.pack(fill=tk.BOTH, expand=True)

        # Tab 3: Structured Collection Summary
        tab_summary = ttk.Frame(self.notebook)
        self.notebook.add(tab_summary, text=" Collection Run Summary ")

        self.summary_text = scrolledtext.ScrolledText(
            tab_summary,
            height=5,
            wrap=tk.WORD,
            font=("Consolas", 10),
            state=tk.DISABLED
        )
        self.summary_text.pack(fill=tk.BOTH, expand=True)

        # Tab 4: Supabase Articles Staging Preview & Inspection
        tab_supabase_articles = ttk.Frame(self.notebook)
        self.notebook.add(tab_supabase_articles, text=" Supabase Articles Staging ")

        self.panel_supabase_articles_tree = ResizablePanel(
            tab_supabase_articles,
            text=" Supabase Articles Staging Table (16 Columns) ",
            min_width=440,
            min_height=80,
            on_resize_callback=self._on_supabase_articles_tree_resize
        )
        self.panel_supabase_articles_tree.pack(side=tk.TOP, anchor=tk.NW, fill=tk.BOTH, expand=True, pady=(0, 4))

        self.supabase_articles_tree = ttk.Treeview(
            self.panel_supabase_articles_tree.content_frame,
            columns=SUPABASE_ARTICLE_COLUMNS,
            show="headings",
            selectmode="browse",
            height=3
        )

        sup_art_col_configs = [
            ("id", "ID (Staging)", 80),
            ("title", "Title", 160),
            ("content", "Content (Raw)", 150),
            ("source", "Source", 80),
            ("created_at", "Created At", 110),
            ("url", "Article URL", 160),
            ("author", "Author", 90),
            ("published_date", "Published Date", 110),
            ("content_hash", "Content Hash", 100),
            ("clean_content", "Clean Content", 150),
            ("processing_status", "Proc Status", 85),
            ("processing_note", "Proc Note", 85),
            ("processed_at", "Processed At", 85),
            ("is_relevant", "Is Relevant", 75),
            ("keyword", "Keyword", 145),
            ("source_type", "Source Type", 85),
        ]
        for col_id, col_name, col_width in sup_art_col_configs:
            self.supabase_articles_tree.heading(col_id, text=col_name)
            self.supabase_articles_tree.column(col_id, width=col_width, minwidth=40, stretch=True)
        metadata_columns = ("id", "title", "source", "keyword", "source_type", "author", "published_date")
        self.supabase_articles_tree.configure(displaycolumns=metadata_columns + tuple(
            name for name in SUPABASE_ARTICLE_COLUMNS if name not in metadata_columns
        ))

        v_scroll_sa = ttk.Scrollbar(self.panel_supabase_articles_tree.content_frame, orient=tk.VERTICAL, command=self.supabase_articles_tree.yview)
        h_scroll_sa = ttk.Scrollbar(self.panel_supabase_articles_tree.content_frame, orient=tk.HORIZONTAL, command=self.supabase_articles_tree.xview)
        self.supabase_articles_tree.configure(yscrollcommand=v_scroll_sa.set, xscrollcommand=h_scroll_sa.set)

        v_scroll_sa.pack(side=tk.RIGHT, fill=tk.Y)
        h_scroll_sa.pack(side=tk.BOTTOM, fill=tk.X)
        self.supabase_articles_tree.pack(fill=tk.BOTH, expand=True)

        self.supabase_articles_tree.bind("<<TreeviewSelect>>", self._on_supabase_article_selected)

        self.panel_supabase_article_detail = ResizablePanel(
            tab_supabase_articles,
            text=" Selected Supabase Article Row Inspection ",
            min_width=440,
            min_height=60,
            on_resize_callback=self._on_supabase_article_detail_resize
        )
        self.panel_supabase_article_detail.pack(side=tk.TOP, anchor=tk.NW, fill=tk.BOTH, expand=True)

        self.supabase_article_detail_text = scrolledtext.ScrolledText(
            self.panel_supabase_article_detail.content_frame,
            height=2,
            wrap=tk.WORD,
            font=("Consolas", 9),
            state=tk.DISABLED
        )
        self.supabase_article_detail_text.pack(fill=tk.BOTH, expand=True)

        # Tab 5: Supabase Comments Staging Preview & Inspection
        tab_supabase_comments = ttk.Frame(self.notebook)
        self.notebook.add(tab_supabase_comments, text=" Supabase Comments Staging ")

        self.panel_supabase_comments_tree = ResizablePanel(
            tab_supabase_comments,
            text=" Supabase Comments Staging Table (6 Schema Columns) ",
            min_width=440,
            min_height=80,
            on_resize_callback=self._on_supabase_comments_tree_resize
        )
        self.panel_supabase_comments_tree.pack(side=tk.TOP, anchor=tk.NW, fill=tk.BOTH, expand=True, pady=(0, 4))

        self.supabase_comments_tree = ttk.Treeview(
            self.panel_supabase_comments_tree.content_frame,
            columns=SUPABASE_COMMENT_COLUMNS,
            show="headings",
            selectmode="browse",
            height=3
        )

        sup_cm_col_configs = [
            ("id", "ID (Staging)", 100),
            ("article_id", "Article ID (Staging)", 120),
            ("text", "Comment Text", 300),
            ("created_at", "Created At", 120),
            ("parent_comment_id", "Parent Comment ID", 120),
            ("published_date", "Published Date", 120)
        ]
        for col_id, col_name, col_width in sup_cm_col_configs:
            self.supabase_comments_tree.heading(col_id, text=col_name)
            self.supabase_comments_tree.column(col_id, width=col_width, minwidth=40, stretch=True)

        v_scroll_sc = ttk.Scrollbar(self.panel_supabase_comments_tree.content_frame, orient=tk.VERTICAL, command=self.supabase_comments_tree.yview)
        h_scroll_sc = ttk.Scrollbar(self.panel_supabase_comments_tree.content_frame, orient=tk.HORIZONTAL, command=self.supabase_comments_tree.xview)
        self.supabase_comments_tree.configure(yscrollcommand=v_scroll_sc.set, xscrollcommand=h_scroll_sc.set)

        v_scroll_sc.pack(side=tk.RIGHT, fill=tk.Y)
        h_scroll_sc.pack(side=tk.BOTTOM, fill=tk.X)
        self.supabase_comments_tree.pack(fill=tk.BOTH, expand=True)

        self.supabase_comments_tree.bind("<<TreeviewSelect>>", self._on_supabase_comment_selected)

        self.panel_supabase_comment_detail = ResizablePanel(
            tab_supabase_comments,
            text=" Selected Supabase Comment Row Inspection ",
            min_width=440,
            min_height=60,
            on_resize_callback=self._on_supabase_comment_detail_resize
        )
        self.panel_supabase_comment_detail.pack(side=tk.TOP, anchor=tk.NW, fill=tk.BOTH, expand=True)

        self.supabase_comment_detail_text = scrolledtext.ScrolledText(
            self.panel_supabase_comment_detail.content_frame,
            height=2,
            wrap=tk.WORD,
            font=("Consolas", 9),
            state=tk.DISABLED
        )
        self.supabase_comment_detail_text.pack(fill=tk.BOTH, expand=True)

        # ---------------------------------------------------------------------
        # Section 4: Output Access Panel
        # ---------------------------------------------------------------------
        self.panel_output = ResizablePanel(
            self.main_frame,
            text=" 4. Generated Dataset Outputs ",
            min_width=340,
            min_height=45,
            on_resize_callback=self._update_workspace_geometry
        )
        self.panel_output.pack(side=tk.TOP, anchor=tk.NW, expand=False)

        out_layout = ttk.Frame(self.panel_output.content_frame)
        out_layout.pack(fill=tk.X, expand=True)

        self.lbl_outputs = ttk.Label(
            out_layout,
            text=("Saved verification runs use the isolated output folder." if self.recollection
                  else "Saved runs appear in data/output/runs/"),
            font=("Segoe UI", 9),
            wraplength=450,
        )

        btn_open_folder = ttk.Button(
            out_layout,
            text="Open Output Folder",
            command=self._on_open_output_folder_clicked
        )
        btn_open_folder.pack(side=tk.RIGHT, padx=(4, 0))

        self.btn_export_supabase = ttk.Button(
            out_layout,
            text="Export Staging CSVs...",
            command=self._on_export_supabase_clicked,
            state=tk.DISABLED
        )
        self.btn_export_supabase.pack(side=tk.RIGHT, padx=(4, 0))

        self.btn_upload_supabase = ttk.Button(
            out_layout,
            text="Upload to Supabase...",
            command=self._on_upload_supabase_clicked,
            state=tk.DISABLED
        )
        self.btn_upload_supabase.pack(side=tk.RIGHT, padx=(4, 0))
        self.lbl_outputs.pack(side=tk.LEFT, fill=tk.X, expand=True)

        # Sub-row in Section 4 for Supabase Validation Status
        sup_status_frame = ttk.Frame(self.panel_output.content_frame)
        sup_status_frame.pack(fill=tk.X, expand=True, pady=(4, 0))

        self.lbl_supabase_status = ttk.Label(
            sup_status_frame,
            text="Supabase Staging Status: Not generated yet",
            font=("Segoe UI", 9, "italic"),
            foreground="#555555"
        )
        self.lbl_supabase_status.pack(side=tk.LEFT, fill=tk.X, expand=True)

        # Register resizable panels for geometry calculations
        self.resizable_panels = [
            self.panel_input,
            self.panel_config,
            self.panel_results,
            self.panel_tree,
            self.panel_detail,
            self.panel_supabase_articles_tree,
            self.panel_supabase_article_detail,
            self.panel_supabase_comments_tree,
            self.panel_supabase_comment_detail,
            self.panel_output
        ]

    # -------------------------------------------------------------------------
    # Event Handlers & User Actions
    # -------------------------------------------------------------------------
    def _on_clear_urls_clicked(self):
        """Clears the URL input text area."""
        self.input_provenance.clear()
        self.url_text.delete("1.0", tk.END)

    def _sync_input_provenance(self, urls):
        present = set(urls)
        for url in self.input_provenance.keys() - present:
            del self.input_provenance[url]

    def _on_url_text_modified(self, _event=None):
        if self.url_text.edit_modified():
            self._sync_input_provenance(parse_url_input(self.url_text.get("1.0", tk.END)))
            self.url_text.edit_modified(False)

    def _on_assign_keyword(self):
        if self.url_text.tag_ranges(tk.SEL):
            text = self.url_text.get("sel.first linestart", "sel.last - 1 char lineend")
        else:
            text = self.url_text.get("insert linestart", "insert lineend")
        urls = list(dict.fromkeys(parse_url_input(text)))
        self._sync_input_provenance(parse_url_input(self.url_text.get("1.0", tk.END)))
        candidates = {url: self.input_provenance.get(url, InputProvenance(origin="manual")) for url in urls}
        editable = [url for url, origin in candidates.items() if origin.origin != "discovery" and not origin.discovery]
        if not editable:
            messagebox.showinfo("Assign Keyword", "Select manual or file-loaded URL lines to assign a keyword.", parent=self.root)
            return
        keyword = simpledialog.askstring("Assign Keyword", f"Keyword for {len(editable)} selected URL(s). Leave blank to clear.",
                                         parent=self.root)
        if keyword is not None:
            value = keyword.strip() or None
            for url in editable:
                self.input_provenance[url] = candidates[url].model_copy(update={"assigned_keyword": value})
            self._append_log(f"Manual keyword {value or '(NULL)'} assigned to {len(editable)} URL(s).")

    def _on_load_file_clicked(self):
        """Opens a file dialog to select a text file containing article URLs."""
        file_path = filedialog.askopenfilename(
            title="Select URL Input File",
            initialdir=os.getcwd(),
            filetypes=[("Text Files", "*.txt"), ("All Files", "*.*")]
        )
        if file_path:
            try:
                with open(file_path, "r", encoding="utf-8") as f:
                    content = f.read()
                self.url_text.delete("1.0", tk.END)
                self.input_provenance.clear()
                self.url_text.insert(tk.END, content)
                self.input_provenance.update({url: InputProvenance(origin="file") for url in parse_url_input(content)})
                self._append_log(f"Loaded URLs from file: {file_path}")
            except Exception as e:
                messagebox.showerror("File Read Error", f"Could not read selected file:\n{str(e)}")

    def _on_open_output_folder_clicked(self):
        """Opens the output directory in Windows Explorer or default file manager."""
        last_saved = self.current_output_files.get("json")
        out_dir = str(Path(last_saved).parent) if last_saved else os.path.abspath(self.DEFAULT_OUTPUT_DIR)
        if not os.path.exists(out_dir):
            os.makedirs(out_dir, exist_ok=True)

        try:
            if sys.platform == "win32":
                os.startfile(out_dir)
            elif sys.platform == "darwin":
                subprocess.Popen(["open", out_dir])
            else:
                subprocess.Popen(["xdg-open", out_dir])
        except Exception as e:
            messagebox.showinfo("Output Location", f"Output folder location:\n{out_dir}")

    def on_start_clicked(self):
        """
        Validates input configuration, disables Start button, and launches worker thread.
        """
        if self.is_collecting or self.is_uploading:
            return

        # 1. Parse URLs
        raw_text = self.url_text.get("1.0", tk.END)
        urls = parse_url_input(raw_text)

        if not urls:
            messagebox.showwarning("No Input URLs", "Please enter at least one article URL before starting collection.")
            return

        # 2. Validate Configuration
        is_valid, parsed_cfg, err_msg = validate_gui_config(
            inter_article_delay_str=self.ent_delay.get().strip(),
            max_articles_str=self.ent_max_articles.get().strip(),
            max_comments_str=self.ent_max_comments.get().strip(),
            navigation_timeout_str=self.ent_timeout.get().strip(),
            topic_str=self.ent_topic.get().strip()
        )

        if not is_valid or not parsed_cfg:
            messagebox.showerror("Configuration Error", f"Invalid input parameters:\n\n{err_msg}")
            return

        # 3. Lock UI Controls
        if self.recollection is not None and not self.recollection.allows(urls):
            messagebox.showerror("Recollection scope", "The input contains URLs outside the reviewed recollection scope.")
            return
        self._sync_input_provenance(urls)
        parsed_cfg["input_provenance"] = {url: self.input_provenance.get(url, InputProvenance(
            origin="recollection" if self.recollection is not None else "manual")) for url in urls}
        parsed_cfg["verify_database"] = self.recollection is not None or self.var_check_collection_db.get()
        parsed_cfg["retry_incomplete"] = self.var_retry_incomplete.get()
        self.collection_cancel.clear()
        self.is_collecting = True
        self.btn_cancel_collection.config(state=tk.NORMAL)
        self.btn_start.config(state=tk.DISABLED)
        self.lbl_status.config(text=f"Status: Starting collection for {len(urls)} URL(s)...")
        self.progress_bar["value"] = 0
        self.progress_bar["maximum"] = len(urls)

        # Clear previous logs, summary, and results table
        self._clear_logs()
        self._clear_summary()
        self._populate_results_table([])
        self.current_staging_dataset = None
        self._clear_supabase_preview()
        self.lbl_supabase_status.config(
            text="Supabase Staging Status: Collection in progress...",
            foreground="#555555"
        )
        self.btn_export_supabase.config(state=tk.DISABLED)
        self.btn_upload_supabase.config(state=tk.DISABLED)
        self.notebook.select(0)  # Switch to logs tab

        self._append_log(f"=== Starting Collection Run ===")
        self._append_log(f"Total Input URLs: {len(urls)}")
        for origin, count in Counter(parsed_cfg["input_provenance"][url].origin for url in urls).items():
            self._append_log(f"{origin}: {count} submitted")
        self._append_log(f"Topic / Label: {parsed_cfg.get('topic_query') or 'None'}")
        self._append_log(f"Parameters: Delay={parsed_cfg['inter_article_delay']}s, "
                         f"Max Articles={parsed_cfg['max_articles']}, "
                         f"Max Comments={parsed_cfg['max_comments_per_article']}, "
                         f"Timeout={parsed_cfg['navigation_timeout_ms'] / 1000.0}s\n")

        # 4. Start Worker Thread
        self.worker_thread = threading.Thread(
            target=self._worker_collection_task,
            args=(urls, parsed_cfg),
            daemon=True
        )
        self.worker_thread.start()

        # 5. Start Queue Polling
        self.root.after(100, self._poll_queue)

    # -------------------------------------------------------------------------
    # Worker Thread (Background Network & Scraping Tasks)
    # -------------------------------------------------------------------------
    def _worker_collection_task(self, urls: List[str], config_dict: Dict[str, Any]):
        """
        Executes batch collection, exports, and summary generation outside the Tkinter main loop.
        Communicates with UI exclusively via self.queue.
        """
        try:
            recollection = getattr(self, "recollection", None)
            if recollection is not None and (not recollection.allows(urls) or not config_dict.get("verify_database")):
                raise ValueError("Recollection requires allowlisted URLs and fresh Supabase verification.")
            provenance = config_dict.get("input_provenance", {})
            manual = InputProvenance(origin="manual")
            submitted = Counter(provenance.get(url, manual).origin for url in urls)
            history = CollectionHistory(self.DEFAULT_OUTPUT_DIR)
            local_index = history.index(retry_incomplete=config_dict.get("retry_incomplete", False))
            for warning in dict.fromkeys(history.warnings):
                self.queue.put(("STATUS", warning))
            cancel = getattr(self, "collection_cancel", None)
            verification = "Unchecked: database duplicate verification was not requested"
            snapshot = None
            if config_dict.get("verify_database"):
                self.queue.put(("STATUS", "Collection preflight: reading Supabase article metadata (read-only)..."))
                config = load_supabase_config()
                if config.is_configured():
                    snapshot = SupabaseUrlChecker(SupabaseClient(config=config)).fetch_accessible_snapshot(cancel_event=cancel)
                if snapshot is None or not snapshot.is_verified_accessible:
                    reason = snapshot.error_message if snapshot else "Supabase connection is not configured."
                    verification = f"Stopped: database verification incomplete. {reason}"
                    self.queue.put(("STATUS", verification))
                    results = [ExtractionResult(requested_url=url, success=False,
                                                error_message=verification, exclusion_stage="pre-navigation",
                                                retrieved_at=datetime.now(timezone.utc).isoformat()) for url in urls]
                    summary = BatchCollector.create_summary(results, topic_query=config_dict.get("topic_query"))
                    summary.database_verification = verification
                    summary.preflight_counts = {"submitted": len(urls), "accepted for extraction": 0}
                    summary.submitted_by_origin = dict(submitted)
                    self.queue.put(("COMPLETE", results, summary, {}, None, None))
                    return
                verification = f"{snapshot.status.value}: {snapshot.total_records_read} RLS-visible records examined"
            self.queue.put(("STATUS", f"Collection preflight: {verification}"))

            collector = BatchCollector(browser_factory=BrowserManager)
            preflight = {}

            def progress(index, total, result):
                self.queue.put(("PROGRESS", index, total, result))

            def preflight_ready(submitted, validated, eligible, exclusions):
                preflight.update({"submitted": submitted, "validated": validated, "accepted for extraction": eligible})
                count_message = f"Collection preflight: {submitted} submitted, {validated} valid, {eligible} eligible"
                self.queue.put(("STATUS", f"{count_message}, {len(exclusions)} excluded before Chromium."))

            results = collector.collect_urls(
                urls, max_comments=config_dict["max_comments_per_article"], max_articles=config_dict["max_articles"],
                inter_article_delay=config_dict["inter_article_delay"], navigation_timeout_ms=config_dict["navigation_timeout_ms"],
                topic_query=config_dict.get("topic_query"), progress_callback=progress,
                supabase_snapshot=snapshot, local_index=local_index, preflight_callback=preflight_ready, cancel_event=cancel,
                input_provenance=provenance,
            )
            articles = [result.article for result in results if result.success and result.article]
            cancelled = cancel is not None and cancel.is_set()
            output_files = export_collection(articles if not cancelled else [], self.DEFAULT_OUTPUT_DIR)
            staging_dataset = staging_error = None
            if output_files:
                try:
                    staging_dataset = SupabaseMapper.build_staging_dataset(articles)
                except Exception as exc:
                    staging_error = str(exc)
            if output_files or any(result.fetch_error_type for result in results):
                try:
                    history.record_collection(results, output_files)
                except (ValueError, OSError) as exc:
                    self.queue.put(("STATUS", f"Local history not updated: {exc}"))
            if cancelled:
                self.queue.put(("STATUS", "Collection cancelled; no new dataset was published."))
            summary = BatchCollector.create_summary(results, output_files=output_files, topic_query=config_dict.get("topic_query"))
            summary.database_verification = verification
            summary.preflight_counts = preflight
            summary.submitted_by_origin = dict(submitted)
            summary.accepted_by_origin = dict(Counter(provenance.get(art.requested_url, manual).origin for art in articles))
            self.queue.put(("COMPLETE", results, summary, output_files, staging_dataset, staging_error))

        except Exception as exc:
            self.queue.put(("ERROR", str(exc)))

    # -------------------------------------------------------------------------
    # UI Thread Queue Polling & Renderer Updates
    # -------------------------------------------------------------------------
    def _poll_queue(self):
        """
        Periodically polls queue on the main Tkinter UI thread to safely update widgets.
        """
        try:
            while True:
                msg = self.queue.get_nowait()
                msg_type = msg[0]

                if msg_type == "STATUS":
                    self._append_log(msg[1])
                    self.lbl_status.config(text=msg[1])
                elif msg_type == "PROGRESS":
                    _, index, total, res = msg
                    log_line = format_result_log_line(res, index, total)
                    self._append_log(log_line)
                    self.progress_bar["value"] = index
                    self.lbl_status.config(text=f"Status: Processing URL {index} of {total}...")

                elif msg_type == "COMPLETE":
                    if len(msg) >= 6:
                        _, results, summary, output_files, staging_dataset, staging_error = msg
                    else:
                        _, results, summary, output_files = msg
                        staging_dataset = None
                        staging_error = None

                    self.progress_bar["value"] = self.progress_bar["maximum"]
                    completion = "Export complete" if output_files else "No new dataset exported"
                    self.lbl_status.config(text=f"Status: {completion} ({len(results)} processed)")
                    self._append_log(f"\n=== {completion} ===")
                    if output_files:
                        self.current_output_files = output_files.copy()
                        run_folder = Path(output_files["json"]).parent
                        filenames = ", ".join(Path(path).name for path in output_files.values())
                        self.lbl_outputs.config(text=f"Run folder: {run_folder}\nFiles: {filenames}")
                        for name, path in output_files.items():
                            self._append_log(f"Exported {name}: {path}")
                    else:
                        self.lbl_outputs.config(text="No new dataset. Open Output Folder shows the last saved run or output root.")
                    self._display_summary(summary)
                    self._populate_results_table(results)

                    # Update Supabase Staging UI State
                    self._handle_supabase_staging_complete(staging_dataset, staging_error)

                    self.is_collecting = False
                    self.btn_cancel_collection.config(state=tk.DISABLED)
                    self.btn_start.config(state=tk.NORMAL)
                    return

                elif msg_type == "ERROR":
                    _, err_text = msg
                    self.lbl_status.config(text="Status: Collection Failed")
                    self._append_log(f"\n[CRITICAL ERROR]: {err_text}")
                    messagebox.showerror("Collection Error", f"An error occurred during collection:\n{err_text}")

                    self.is_collecting = False
                    self.btn_cancel_collection.config(state=tk.DISABLED)
                    self.btn_start.config(state=tk.NORMAL)
                    return

                elif msg_type == "SUPABASE_UPLOAD_COMPLETE":
                    self.is_uploading = False
                    self.btn_start.config(state=tk.NORMAL)
                    _, summary = msg
                    self.btn_upload_supabase.config(state=tk.NORMAL)
                    status_text = "Supabase Upload Complete (Success)" if summary.success else "Supabase Upload Completed with Issues"
                    color = "green" if summary.success else "#b86b00"
                    self.lbl_supabase_status.config(text=f"Supabase Upload: {status_text}", foreground=color)
                    self._append_log(f"\n[SUPABASE UPLOAD COMPLETE]: {status_text}")

                    SupabaseUploadSummaryDialog(parent=self.root, summary=summary)

                elif msg_type == "SUPABASE_UPLOAD_ERROR":
                    self.is_uploading = False
                    self.btn_start.config(state=tk.NORMAL)
                    _, err_text = msg
                    self.btn_upload_supabase.config(state=tk.NORMAL)
                    self.lbl_supabase_status.config(text=f"Supabase Upload Failed: {err_text}", foreground="red")
                    self._append_log(f"\n[SUPABASE UPLOAD ERROR]: {err_text}")
                    messagebox.showerror("Upload Error", f"An error occurred during Supabase upload:\n{err_text}")

        except queue.Empty:
            pass

        if self.is_collecting or self.is_uploading:
            self.root.after(100, self._poll_queue)

    def _append_log(self, message: str):
        """Appends a line to the log text widget on the main thread."""
        self.log_text.config(state=tk.NORMAL)
        self.log_text.insert(tk.END, message + "\n")
        self.log_text.see(tk.END)
        self.log_text.config(state=tk.DISABLED)

    def _clear_logs(self):
        """Clears the log text widget."""
        self.log_text.config(state=tk.NORMAL)
        self.log_text.delete("1.0", tk.END)
        self.log_text.config(state=tk.DISABLED)

    def _display_summary(self, summary: CollectionSummary):
        """Displays formatted collection summary in the summary text widget."""
        self.summary_text.config(state=tk.NORMAL)
        self.summary_text.delete("1.0", tk.END)
        self.summary_text.insert(tk.END, summary.format_terminal_summary())
        self.summary_text.config(state=tk.DISABLED)

    def _clear_summary(self):
        """Clears the summary text widget."""
        self.summary_text.config(state=tk.NORMAL)
        self.summary_text.delete("1.0", tk.END)
        self.summary_text.config(state=tk.DISABLED)

    def _populate_results_table(self, results: List[ExtractionResult]):
        """Populates the Research Article Results treeview table and updates inspection panel."""
        self.current_results = list(results)

        for item in self.results_tree.get_children():
            self.results_tree.delete(item)

        for i, res in enumerate(results):
            row_vals = format_article_table_row(res)
            self.results_tree.insert("", tk.END, iid=str(i), values=row_vals)

        if results:
            first_item = self.results_tree.get_children()[0]
            self.results_tree.selection_set(first_item)
            self.results_tree.focus(first_item)
            self._on_tree_selection_changed(None)
        else:
            self._clear_detail_pane()

    def _on_tree_selection_changed(self, event=None):
        """Event handler for Treeview row selection; displays article inspection details."""
        selected_items = self.results_tree.selection()
        if not selected_items:
            self._clear_detail_pane()
            return

        try:
            index = int(selected_items[0])
            if 0 <= index < len(self.current_results):
                res = self.current_results[index]
                detail_str = format_article_detail_text(res)
                self.detail_text.config(state=tk.NORMAL)
                self.detail_text.delete("1.0", tk.END)
                self.detail_text.insert(tk.END, detail_str)
                self.detail_text.config(state=tk.DISABLED)
        except (ValueError, IndexError):
            self._clear_detail_pane()

    def _clear_detail_pane(self):
        """Clears the article detail inspection pane."""
        self.detail_text.config(state=tk.NORMAL)
        self.detail_text.delete("1.0", tk.END)
        self.detail_text.config(state=tk.DISABLED)

    # -------------------------------------------------------------------------
    # Supabase Staging Preview & Export Helpers
    # -------------------------------------------------------------------------
    def _handle_supabase_staging_complete(
        self,
        staging_dataset: Optional[SupabaseStagingDataset],
        staging_error: Optional[str]
    ):
        """
        Handles post-collection Supabase staging state update on the main thread.
        Isolates staging state updates so failures do not affect standard collection output.
        """
        if staging_error:
            self.current_staging_dataset = None
            self._clear_supabase_preview()
            self.lbl_supabase_status.config(
                text=f"Supabase Staging Error: {staging_error}",
                foreground="red"
            )
            self.btn_export_supabase.config(state=tk.DISABLED)
            self.btn_upload_supabase.config(state=tk.DISABLED)
            self._append_log(f"[SUPABASE STAGING ERROR]: {staging_error}")

        elif staging_dataset:
            self.current_staging_dataset = staging_dataset
            self._populate_supabase_preview(staging_dataset)

            errors = staging_dataset.validation_errors
            warnings = staging_dataset.validation_warnings

            if errors:
                self.lbl_supabase_status.config(
                    text=f"Supabase Staging Invalid: {len(errors)} error(s), {len(warnings)} warning(s)",
                    foreground="red"
                )
                self.btn_export_supabase.config(state=tk.DISABLED)
                self.btn_upload_supabase.config(state=tk.DISABLED)
                self._append_log(f"[SUPABASE STAGING INVALID]: {len(errors)} error(s) prevent Supabase export.")
                for err in errors:
                    self._append_log(f"  • [ERROR] {err}")
            else:
                art_cnt = len(staging_dataset.articles)
                cm_cnt = len(staging_dataset.comments)
                if warnings:
                    self.lbl_supabase_status.config(
                        text=f"Supabase Staging Ready: {art_cnt} article(s), {cm_cnt} comment(s) ({len(warnings)} warning(s))",
                        foreground="#b86b00"
                    )
                    self._append_log(f"[SUPABASE STAGING READY]: Staging dataset built with {len(warnings)} warning(s). Export enabled.")
                    for w in warnings:
                        self._append_log(f"  • [WARNING] {w}")
                else:
                    self.lbl_supabase_status.config(
                        text=f"Supabase Staging Ready: {art_cnt} article(s), {cm_cnt} comment(s) (Valid)",
                        foreground="green"
                    )
                    self._append_log(f"[SUPABASE STAGING READY]: Staging dataset valid ({art_cnt} articles, {cm_cnt} comments). Export enabled.")

                self.btn_export_supabase.config(state=tk.NORMAL)
                self.btn_upload_supabase.config(state=tk.NORMAL)

        else:
            self.current_staging_dataset = None
            self._clear_supabase_preview()
            self.lbl_supabase_status.config(
                text="Supabase Staging Status: No articles collected.",
                foreground="#555555"
            )
            self.btn_export_supabase.config(state=tk.DISABLED)
            self.btn_upload_supabase.config(state=tk.DISABLED)

    def _populate_supabase_preview(self, dataset: SupabaseStagingDataset):
        """
        Populates both Supabase preview treeviews (Articles and Comments) and selects first row if present.
        """
        # Populate Articles Treeview
        for item in self.supabase_articles_tree.get_children():
            self.supabase_articles_tree.delete(item)

        for i, row in enumerate(dataset.articles):
            vals = format_supabase_article_tree_row(row)
            self.supabase_articles_tree.insert("", tk.END, iid=str(i), values=vals)

        if dataset.articles:
            first_art = self.supabase_articles_tree.get_children()[0]
            self.supabase_articles_tree.selection_set(first_art)
            self.supabase_articles_tree.focus(first_art)
            self._on_supabase_article_selected(None)
        else:
            self._clear_supabase_article_detail()

        # Populate Comments Treeview
        for item in self.supabase_comments_tree.get_children():
            self.supabase_comments_tree.delete(item)

        for i, row in enumerate(dataset.comments):
            vals = format_supabase_comment_tree_row(row)
            self.supabase_comments_tree.insert("", tk.END, iid=str(i), values=vals)

        if dataset.comments:
            first_cm = self.supabase_comments_tree.get_children()[0]
            self.supabase_comments_tree.selection_set(first_cm)
            self.supabase_comments_tree.focus(first_cm)
            self._on_supabase_comment_selected(None)
        else:
            self._clear_supabase_comment_detail()

    def _clear_supabase_preview(self):
        """Clears both Supabase preview treeviews and detail panes."""
        for item in self.supabase_articles_tree.get_children():
            self.supabase_articles_tree.delete(item)
        for item in self.supabase_comments_tree.get_children():
            self.supabase_comments_tree.delete(item)
        self._clear_supabase_article_detail()
        self._clear_supabase_comment_detail()

    def _on_supabase_article_selected(self, event=None):
        """Event handler for Supabase Article treeview row selection."""
        if not self.current_staging_dataset:
            self._clear_supabase_article_detail()
            return
        selected = self.supabase_articles_tree.selection()
        if not selected:
            self._clear_supabase_article_detail()
            return
        try:
            idx = int(selected[0])
            if 0 <= idx < len(self.current_staging_dataset.articles):
                row = self.current_staging_dataset.articles[idx]
                detail_str = format_supabase_article_detail(row)
                self.supabase_article_detail_text.config(state=tk.NORMAL)
                self.supabase_article_detail_text.delete("1.0", tk.END)
                self.supabase_article_detail_text.insert(tk.END, detail_str)
                self.supabase_article_detail_text.config(state=tk.DISABLED)
        except (ValueError, IndexError):
            self._clear_supabase_article_detail()

    def _clear_supabase_article_detail(self):
        """Clears the Supabase Article detail inspection pane."""
        self.supabase_article_detail_text.config(state=tk.NORMAL)
        self.supabase_article_detail_text.delete("1.0", tk.END)
        self.supabase_article_detail_text.config(state=tk.DISABLED)

    def _on_supabase_comment_selected(self, event=None):
        """Event handler for Supabase Comment treeview row selection."""
        if not self.current_staging_dataset:
            self._clear_supabase_comment_detail()
            return
        selected = self.supabase_comments_tree.selection()
        if not selected:
            self._clear_supabase_comment_detail()
            return
        try:
            idx = int(selected[0])
            if 0 <= idx < len(self.current_staging_dataset.comments):
                row = self.current_staging_dataset.comments[idx]
                detail_str = format_supabase_comment_detail(row)
                self.supabase_comment_detail_text.config(state=tk.NORMAL)
                self.supabase_comment_detail_text.delete("1.0", tk.END)
                self.supabase_comment_detail_text.insert(tk.END, detail_str)
                self.supabase_comment_detail_text.config(state=tk.DISABLED)
        except (ValueError, IndexError):
            self._clear_supabase_comment_detail()

    def _clear_supabase_comment_detail(self):
        """Clears the Supabase Comment detail inspection pane."""
        self.supabase_comment_detail_text.config(state=tk.NORMAL)
        self.supabase_comment_detail_text.delete("1.0", tk.END)
        self.supabase_comment_detail_text.config(state=tk.DISABLED)

    def _on_export_supabase_clicked(self):
        """
        Prompts user for export directory and exports current SupabaseStagingDataset to articles_supabase.csv and comments_supabase.csv.
        """
        if not self.current_staging_dataset or self.current_staging_dataset.validation_errors:
            messagebox.showwarning(
                "Export Unavailable",
                "Cannot export Supabase staging CSVs because the staging dataset is missing or contains validation errors."
            )
            return

        target_dir = filedialog.askdirectory(
            title="Select Output Folder for Supabase Staging CSVs",
            initialdir=str(Path(self.current_output_files["json"]).parent)
            if self.current_output_files else os.path.abspath(self.DEFAULT_OUTPUT_DIR)
        )
        if not target_dir:
            return

        try:
            paths = SupabaseCSVExporter.export(self.current_staging_dataset, output_dir=target_dir)
            art_csv = paths.get("articles_csv", "")
            cm_csv = paths.get("comments_csv", "")
            self._append_log(f"\n[SUPABASE EXPORT SUCCESSFUL]:")
            self._append_log(f"  • Articles Staging CSV: {art_csv}")
            self._append_log(f"  • Comments Staging CSV: {cm_csv}")

            messagebox.showinfo(
                "Supabase Export Successful",
                f"Saved local staging CSVs. Use the dry run for a database-verified insert subset.\n\n"
                f"Articles: {art_csv}\n"
                f"Comments: {cm_csv}"
            )
        except Exception as e:
            self._append_log(f"[SUPABASE EXPORT ERROR]: Failed to write CSV files: {str(e)}")
            messagebox.showerror("Export Failed", f"An error occurred while exporting Supabase staging CSVs:\n\n{str(e)}")

    def _on_upload_supabase_clicked(self):
        """
        Launches the Supabase Direct Upload configuration & dry run dialog.
        """
        if not self.current_staging_dataset or self.current_staging_dataset.validation_errors:
            messagebox.showwarning(
                "Upload Unavailable",
                "Cannot upload to Supabase because the staging dataset is missing or contains validation errors."
            )
            return

        SupabaseUploadDialog(
            parent=self.root,
            dataset=self.current_staging_dataset,
            on_start_upload=self._start_supabase_upload
        )

    def _start_supabase_upload(self, config, dry_run_result):
        """
        Launches worker thread to execute direct upload to Supabase.
        """
        if self.is_uploading or self.is_collecting:
            return
        self.is_uploading = True
        self.btn_start.config(state=tk.DISABLED)
        self._append_log("\n=== Starting Direct Upload to Supabase ===")
        self.lbl_supabase_status.config(
            text="Supabase Upload: Upload in progress...",
            foreground="#0055aa"
        )
        self.btn_upload_supabase.config(state=tk.DISABLED)

        thread = threading.Thread(
            target=self._worker_supabase_upload_task,
            args=(self.current_staging_dataset, config, dry_run_result, self.current_output_files.get("json")),
            daemon=True
        )
        thread.start()
        self.root.after(100, self._poll_queue)

    def _worker_supabase_upload_task(self, dataset, config, dry_run_result, export_path=None):
        """
        Executes upload in background worker thread and posts summary to queue.
        """
        try:
            client = SupabaseClient(config=config)
            uploader = SupabaseUploader(client=client)
            summary = uploader.execute_upload(dataset, dry_run_result=dry_run_result)
            if export_path:
                try:
                    receipt = Path(export_path).with_name(f"upload-{uuid4().hex}.json")
                    receipt.write_text(summary.model_dump_json(indent=2), encoding="utf-8")
                    summary.logs.append(f"Local upload outcome record: {receipt}")
                except (ValueError, OSError) as exc:
                    summary.logs.append(f"Local upload receipt could not be saved: {exc}")
                try:
                    CollectionHistory(self.DEFAULT_OUTPUT_DIR).record_upload(export_path, dataset, summary)
                except (ValueError, OSError) as exc:
                    summary.logs.append(f"Local history upload status could not be updated: {exc}")
            self.queue.put(("SUPABASE_UPLOAD_COMPLETE", summary))
        except Exception as ex:
            self.queue.put(("SUPABASE_UPLOAD_ERROR", str(ex)))

    def _on_discover_candidates_clicked(self):
        """Opens the Candidate Article Discovery dialog."""
        initial_topic = self.ent_topic.get().strip()
        CandidateDiscoveryDialog(
            parent=self.root,
            initial_topic=initial_topic,
            on_import_callback=self._on_candidates_imported,
            output_root=self.DEFAULT_OUTPUT_DIR
        )

    def _on_candidates_imported(self, candidates: List[CandidateArticle | str], topic_query: str):
        """Callback handling candidate URLs imported from the discovery dialog."""
        if not candidates:
            return

        current_content = self.url_text.get("1.0", tk.END).strip()
        present = IdentityIndex()
        current_urls = parse_url_input(current_content)
        self._sync_input_provenance(current_urls)
        for url in current_urls:
            identity = ArticleIdentity.from_url(url)
            if identity.platform:
                present.add(IdentityRecord(identity))
        accepted = []
        added = {}
        for candidate in candidates:
            url = candidate if isinstance(candidate, str) else candidate.url
            identity = ArticleIdentity.from_url(url)
            if identity.platform and not present.matches(identity):
                present.add(IdentityRecord(identity))
                accepted.append(url)
                added[url] = InputProvenance(origin="discovery", discovery=None if isinstance(candidate, str) else candidate.provenance)
        excluded = len(candidates) - len(accepted)
        if excluded:
            self._append_log(f"Import excluded {excluded} unsupported or repeated candidate URL(s).")
        if not accepted:
            return
        prefix = "\n" if current_content and not self.url_text.get("1.0", "end-1c").endswith("\n") else ""
        self.url_text.insert("end-1c", prefix + "\n".join(accepted) + "\n")
        self.input_provenance.update(added)

        if topic_query and not self.ent_topic.get().strip():
            self.ent_topic.delete(0, tk.END)
            self.ent_topic.insert(0, topic_query)

        for keyword, count in Counter(origin.keyword for origin in added.values()).items():
            self._append_log(f"Imported {count} candidate URL(s). Discovery keyword: {keyword or '(NULL)'}.")
        origin_totals = Counter(origin.keyword for origin in self.input_provenance.values() if origin.origin == "discovery")
        self._append_log("Discovery inputs: " + ", ".join(f"{keyword or '(NULL)'} ({count})" for keyword, count in origin_totals.items()))
        self.lbl_status.config(text=f"Status: Imported {len(accepted)} candidate URL(s). Ready to collect.")

    def on_close(self):
        if self.is_uploading:
            messagebox.showinfo("Upload in progress", "Wait for upload verification before closing.")
            return
        if self.is_collecting:
            self.collection_cancel.set()
            self.lbl_status.config(text="Cancelling collection. Close after the current request finishes.")
            return
        self.root.destroy()


class CandidateDiscoveryDialog(tk.Toplevel):
    """
    Tkinter Toplevel dialog for candidate article discovery and interactive preview/selection.
    Supports independent Yahoo/MSN candidate targets, read-only Supabase URL duplicate checking,
    conditional pagination, candidate verification status display, and legacy combined max candidates mode.
    """
    def __init__(
        self,
        parent: tk.Tk,
        initial_topic: str = "",
        on_import_callback=None,
        url_checker=None,
        http_fetcher=None,
        supabase_config=None,
        output_root="data/output"
    ):
        super().__init__(parent)
        self.title("Candidate Article Discovery & Preview")
        self.geometry("960x700")
        self.minsize(640, 480)

        self.output_root = output_root
        self.on_import_callback = on_import_callback
        self.queue: queue.Queue = queue.Queue()
        self.cancel_event = threading.Event()
        self.is_discovering = False
        self.preview_candidates: Dict[str, CandidateArticle] = {}
        self.discovered_candidates: List[CandidateArticle] = []
        self._url_checker_override = url_checker
        self._http_fetcher_override = http_fetcher
        self._supabase_config_override = supabase_config

        # Determine local safe Supabase configuration availability without network requests
        try:
            cfg = self._supabase_config_override if self._supabase_config_override is not None else load_supabase_config()
            supabase_configured = cfg.is_configured()
        except Exception:
            supabase_configured = False

        self.var_supabase_check = tk.BooleanVar(self, value=supabase_configured)
        self.var_legacy_mode = tk.BooleanVar(self, value=False)

        self._create_widgets(initial_topic)
        self.protocol("WM_DELETE_WINDOW", self._on_close_dialog)
        self.transient(parent)
        self.grab_set()

    def _create_widgets(self, initial_topic: str):
        main_frame = ttk.Frame(self, padding="10")
        main_frame.pack(fill=tk.BOTH, expand=True)

        # 1. Search Query & Filtering Parameters
        param_group = ttk.LabelFrame(main_frame, text=" 1. Search Topic & Discovery Filters ", padding="8")
        param_group.pack(fill=tk.X, expand=False, pady=(0, 8))

        grid = ttk.Frame(param_group)
        grid.pack(fill=tk.X, expand=True)

        # Configure columns so text entry fields stretch with window width
        grid.columnconfigure(1, weight=1)
        grid.columnconfigure(4, weight=1)

        # --- Row 0: Topic Query (Full Width Stretch) ---
        ttk.Label(grid, text="Discovery Search Query (Optional):").grid(row=0, column=0, sticky=tk.W, padx=(0, 4), pady=3)
        self.ent_query = ttk.Entry(grid)
        self.ent_query.insert(0, initial_topic)
        self.ent_query.grid(row=0, column=1, columnspan=4, sticky=tk.EW, padx=(0, 0), pady=3)

        # --- Row 1: Query Help Text ---
        lbl_query_help = ttk.Label(
            grid,
            text="Optional query for external news search. If left blank, Include Keywords will be used.",
            font=("Segoe UI", 8, "italic"),
            foreground="#555555",
            wraplength=600
        )
        lbl_query_help.grid(row=1, column=1, columnspan=4, sticky=tk.W, pady=(0, 4))

        # --- Row 2: Sources & Independent Targets ---
        ttk.Label(grid, text="Sources & Targets:").grid(row=2, column=0, sticky=tk.W, padx=(0, 4), pady=3)
        sources_subframe = ttk.Frame(grid)
        sources_subframe.grid(row=2, column=1, sticky=tk.W, pady=3)

        self.var_yahoo = tk.BooleanVar(self, value=True)
        self.var_msn = tk.BooleanVar(self, value=True)

        self.var_target_yahoo = tk.StringVar(self, value="50")
        self.var_target_msn = tk.StringVar(self, value="50")
        self.var_max = tk.StringVar(self, value="20")

        self.var_target_yahoo.trace_add("write", lambda *args: self._update_mode_description())
        self.var_target_msn.trace_add("write", lambda *args: self._update_mode_description())
        self.var_max.trace_add("write", lambda *args: self._update_mode_description())

        self.chk_yahoo = ttk.Checkbutton(sources_subframe, text="Yahoo News", variable=self.var_yahoo, command=self._on_source_toggled)
        self.chk_yahoo.pack(side=tk.LEFT, padx=(0, 2))

        ttk.Label(sources_subframe, text="Target:").pack(side=tk.LEFT, padx=(2, 2))
        self.ent_target_yahoo = ttk.Entry(sources_subframe, width=5, textvariable=self.var_target_yahoo)

        self.ent_target_yahoo.pack(side=tk.LEFT, padx=(0, 10))

        self.chk_msn = ttk.Checkbutton(sources_subframe, text="MSN", variable=self.var_msn, command=self._on_source_toggled)
        self.chk_msn.pack(side=tk.LEFT, padx=(0, 2))

        ttk.Label(sources_subframe, text="Target:").pack(side=tk.LEFT, padx=(2, 2))
        self.ent_target_msn = ttk.Entry(sources_subframe, width=5, textvariable=self.var_target_msn)

        self.ent_target_msn.pack(side=tk.LEFT, padx=(0, 4))

        # Legacy Combined Max Candidates controls
        self.chk_legacy = ttk.Checkbutton(
            grid,
            text="Legacy Combined Max:",
            variable=self.var_legacy_mode,
            command=self._on_legacy_toggled
        )
        self.chk_legacy.grid(row=2, column=3, sticky=tk.E, padx=(10, 4), pady=3)

        self.ent_max = ttk.Entry(grid, width=6, textvariable=self.var_max)

        self.ent_max.config(state=tk.DISABLED)
        self.ent_max.grid(row=2, column=4, sticky=tk.W, pady=3)

        # --- Row 3: Include & Exclude Keywords ---
        ttk.Label(grid, text="Include Keywords:").grid(row=3, column=0, sticky=tk.W, padx=(0, 4), pady=3)
        inc_subframe = ttk.Frame(grid)
        inc_subframe.grid(row=3, column=1, sticky=tk.EW, pady=3)
        inc_subframe.columnconfigure(0, weight=1)

        self.ent_inc = ttk.Entry(inc_subframe)
        self.ent_inc.grid(row=0, column=0, sticky=tk.EW, padx=(0, 4))
        ttk.Label(inc_subframe, text="Mode:").grid(row=0, column=1, sticky=tk.W, padx=(2, 2))
        self.cmb_inc_mode = ttk.Combobox(inc_subframe, values=["ALL", "ANY"], width=5, state="readonly")
        self.cmb_inc_mode.set("ALL")
        self.cmb_inc_mode.grid(row=0, column=2, sticky=tk.W)

        ttk.Label(grid, text="Exclude Keywords:").grid(row=3, column=3, sticky=tk.E, padx=(16, 4), pady=3)
        self.ent_exc = ttk.Entry(grid)
        self.ent_exc.grid(row=3, column=4, sticky=tk.EW, pady=3)

        # --- Row 4: Supabase Duplicate Check & Search Button ---
        supabase_subframe = ttk.Frame(grid)
        supabase_subframe.grid(row=4, column=0, columnspan=3, sticky=tk.W, pady=(4, 4))

        self.chk_supabase = ttk.Checkbutton(
            supabase_subframe,
            text="Check existing URLs in Supabase (read-only)",
            variable=self.var_supabase_check,
            command=self._on_supabase_toggled
        )
        self.chk_supabase.pack(anchor=tk.W)

        self.lbl_mode_desc = ttk.Label(
            supabase_subframe,
            text="",
            font=("Segoe UI", 8, "italic"),
            foreground="#444444",
            wraplength=520
        )
        self.lbl_mode_desc.pack(anchor=tk.W, pady=(2, 0))

        self.btn_search = ttk.Button(grid, text="Discover Candidates", command=self.on_discover_clicked)
        self.btn_search.grid(row=4, column=3, columnspan=2, sticky=tk.E, pady=(4, 4))

        # Keyword Help Note
        lbl_kw_help = ttk.Label(
            param_group,
            text="Keyword rules: Comma-separated (e.g. AI, Education). ALL (default) matches all terms; ANY with blank query queries each keyword separately.",
            font=("Segoe UI", 8, "italic"),
            foreground="#555555"
        )
        lbl_kw_help.pack(anchor=tk.W, pady=(2, 0))

        # Status & Progress
        self.lbl_status = ttk.Label(main_frame, text="Status: Enter query or keywords and click Discover Candidates", font=("Segoe UI", 9, "italic"))
        self.lbl_status.pack(fill=tk.X, expand=False, pady=(0, 2))

        # Discovery Diagnostics Report Panel
        self.txt_diagnostics = scrolledtext.ScrolledText(main_frame, height=5, font=("Consolas", 8), wrap=tk.WORD)
        self.txt_diagnostics.pack(fill=tk.X, expand=False, pady=(0, 6))
        self.txt_diagnostics.insert(tk.END, "Discovery Diagnostics: Ready.")
        self.txt_diagnostics.config(state=tk.DISABLED)

        # 2. Candidate Preview & Selection Table
        table_group = ttk.LabelFrame(main_frame, text=" 2. Discovered Candidates Preview & Selection ", padding="8")
        table_group.pack(fill=tk.BOTH, expand=True, pady=(0, 8))

        columns = ("select", "platform", "db_status", "title", "pub_date", "domain", "url", "keyword")
        self.tree = ttk.Treeview(table_group, columns=columns, show="headings", selectmode="extended")
        self.tree.configure(displaycolumns=("select", "platform", "db_status", "keyword", "title", "pub_date", "domain", "url"))

        self.tree.heading("select", text="Select")
        self.tree.column("select", width=55, minwidth=40, stretch=False)
        self.tree.heading("platform", text="Platform")
        self.tree.column("platform", width=95, minwidth=60, stretch=False)
        self.tree.heading("db_status", text="DB Status")
        self.tree.column("db_status", width=90, minwidth=70, stretch=False)
        self.tree.heading("title", text="Headline Title")
        self.tree.column("title", width=250, minwidth=100, stretch=True)
        self.tree.heading("pub_date", text="Publication Date")
        self.tree.column("pub_date", width=110, minwidth=80, stretch=False)
        self.tree.heading("domain", text="Domain")
        self.tree.column("domain", width=105, minwidth=80, stretch=False)
        self.tree.heading("url", text="Validated Article URL")
        self.tree.column("url", width=200, minwidth=100, stretch=True)
        self.tree.heading("keyword", text="Discovery Keyword")
        self.tree.column("keyword", width=130, minwidth=95, stretch=False)

        v_scroll = ttk.Scrollbar(table_group, orient=tk.VERTICAL, command=self.tree.yview)
        h_scroll = ttk.Scrollbar(table_group, orient=tk.HORIZONTAL, command=self.tree.xview)
        self.tree.configure(yscrollcommand=v_scroll.set, xscrollcommand=h_scroll.set)

        v_scroll.pack(side=tk.RIGHT, fill=tk.Y)
        h_scroll.pack(side=tk.BOTTOM, fill=tk.X)
        self.tree.pack(fill=tk.BOTH, expand=True)

        self.tree.bind("<Button-1>", self._on_tree_click)

        # 3. Action Toolbar
        action_bar = ttk.Frame(main_frame)
        action_bar.pack(fill=tk.X, expand=False)

        btn_select_all = ttk.Button(action_bar, text="Select All", command=self._on_select_all)
        btn_select_all.pack(side=tk.LEFT, padx=(0, 4))

        btn_deselect_all = ttk.Button(action_bar, text="Deselect All", command=self._on_deselect_all)
        btn_deselect_all.pack(side=tk.LEFT, padx=(0, 4))

        btn_import = ttk.Button(action_bar, text="Import Selected Candidates to URL Input", command=self._on_import_clicked)
        btn_import.pack(side=tk.RIGHT)

        self._update_mode_description()

    def _on_source_toggled(self):
        """Enables or disables target entry fields when source checkboxes are toggled."""
        if not self.var_legacy_mode.get():
            if self.var_yahoo.get():
                self.ent_target_yahoo.config(state=tk.NORMAL)
            else:
                self.ent_target_yahoo.config(state=tk.DISABLED)

            if self.var_msn.get():
                self.ent_target_msn.config(state=tk.NORMAL)
            else:
                self.ent_target_msn.config(state=tk.DISABLED)
        self._update_mode_description()

    def _on_legacy_toggled(self):
        """Toggles between per-source targeted mode and legacy combined max candidates mode."""
        if self.var_legacy_mode.get():
            self.ent_max.config(state=tk.NORMAL)
            self.ent_target_yahoo.config(state=tk.DISABLED)
            self.ent_target_msn.config(state=tk.DISABLED)
        else:
            self.ent_max.config(state=tk.DISABLED)
            self.chk_supabase.config(state=tk.NORMAL)
            if self.var_yahoo.get():
                self.ent_target_yahoo.config(state=tk.NORMAL)
            if self.var_msn.get():
                self.ent_target_msn.config(state=tk.NORMAL)
        self._update_mode_description()

    def _on_supabase_toggled(self):
        """Updates the descriptive text when the Supabase check box is toggled."""
        self._update_mode_description()

    def _update_mode_description(self, *args):
        """Updates subtitle text explaining the exact discovery outcome."""
        if not hasattr(self, "lbl_mode_desc"):
            return
        if self.var_legacy_mode.get():
            max_raw = self.var_max.get().strip() if hasattr(self, "var_max") else (self.ent_max.get().strip() if hasattr(self, "ent_max") else "20")
            max_val = max_raw if max_raw else "[target unset]"
            self.lbl_mode_desc.config(
                text=(f"Legacy discovery mode: Find up to {max_val} total candidates across enabled sources. "
                      + ("Excludes matches in RLS-visible Supabase records." if self.var_supabase_check.get()
                         else "Database verification is off."))
            )
            return

        y_raw = self.var_target_yahoo.get().strip() if hasattr(self, "var_target_yahoo") else (self.ent_target_yahoo.get().strip() if hasattr(self, "ent_target_yahoo") else "50")
        y_val = y_raw if y_raw else "[target unset]"
        m_raw = self.var_target_msn.get().strip() if hasattr(self, "var_target_msn") else (self.ent_target_msn.get().strip() if hasattr(self, "ent_target_msn") else "50")
        m_val = m_raw if m_raw else "[target unset]"
        y_str = f"{y_val} from Yahoo News" if self.var_yahoo.get() else ""
        m_str = f"{m_val} from MSN" if self.var_msn.get() else ""
        sources_str = " and ".join(s for s in [y_str, m_str] if s) or "0 from selected sources"

        if self.var_supabase_check.get():
            self.lbl_mode_desc.config(
                text=f"Database-checked targeted discovery: Find up to {sources_str}, excluding matches in accessible Supabase records (subject to database permissions / RLS)."
            )
        else:
            self.lbl_mode_desc.config(
                text=f"Unchecked targeted discovery: Find up to {sources_str}; database uniqueness is NOT verified."
            )

    def _on_tree_click(self, event):
        """Toggles check state when clicking the select column."""
        region = self.tree.identify_region(event.x, event.y)
        if region == "cell":
            col = self.tree.identify_column(event.x)
            if col == "#1":  # 'select' column
                item_id = self.tree.identify_row(event.y)
                if item_id:
                    vals = list(self.tree.item(item_id, "values"))
                    vals[0] = "[  ]" if vals[0] == "[X]" else "[X]"
                    self.tree.item(item_id, values=vals)

    def _on_select_all(self):
        for item in self.tree.get_children():
            vals = list(self.tree.item(item, "values"))
            vals[0] = "[X]"
            self.tree.item(item, values=vals)

    def _on_deselect_all(self):
        for item in self.tree.get_children():
            vals = list(self.tree.item(item, "values"))
            vals[0] = "[  ]"
            self.tree.item(item, values=vals)

    def on_discover_clicked(self):
        if self.is_discovering:
            return

        query = self.ent_query.get().strip()
        inc_kws = [k.strip() for k in self.ent_inc.get().split(",") if k.strip()]
        inc_mode = (self.cmb_inc_mode.get() or "ALL").strip().upper()
        exc_kws = [k.strip() for k in self.ent_exc.get().split(",") if k.strip()]

        if not query and not inc_kws:
            messagebox.showwarning("Input Required", "Please enter a Discovery Search Query or at least one Include Keyword.")
            return

        if not self.var_yahoo.get() and not self.var_msn.get():
            messagebox.showwarning("Input Error", "Please select at least one source (Yahoo News or MSN).")
            return

        is_legacy = self.var_legacy_mode.get()
        max_cands = None
        target_yahoo = None
        target_msn = None

        if is_legacy:
            try:
                max_cands = int(self.ent_max.get().strip())
                if max_cands <= 0:
                    raise ValueError()
            except ValueError:
                messagebox.showerror("Input Error", "Max Candidates must be a positive integer.")
                return
        else:
            if self.var_yahoo.get():
                try:
                    target_yahoo = int(self.ent_target_yahoo.get().strip())
                    if target_yahoo < 0:
                        raise ValueError()
                except ValueError:
                    messagebox.showerror("Input Error", "Yahoo News target must be a non-negative integer.")
                    return
            else:
                target_yahoo = 0

            if self.var_msn.get():
                try:
                    target_msn = int(self.ent_target_msn.get().strip())
                    if target_msn < 0:
                        raise ValueError()
                except ValueError:
                    messagebox.showerror("Input Error", "MSN target must be a non-negative integer.")
                    return
            else:
                target_msn = 0

            if (target_yahoo or 0) + (target_msn or 0) <= 0:
                messagebox.showerror("Input Error", "At least one selected source must have a target greater than 0.")
                return

        do_supabase_check = self.var_supabase_check.get()
        if do_supabase_check:
            # Check local config without network request
            try:
                cfg = self._supabase_config_override if self._supabase_config_override is not None else load_supabase_config()
                if not cfg.is_configured():
                    messagebox.showerror(
                        "Supabase Configuration Missing",
                        "Supabase connection parameters are not configured locally.\n\n"
                        "Please configure Supabase connection parameters in settings, or uncheck "
                        "'Check existing URLs in Supabase' to run unchecked discovery."
                    )
                    return
            except Exception as e:
                messagebox.showerror("Configuration Error", f"Failed to read local Supabase configuration:\n{str(e)}")
                return

        self.cancel_event.clear()
        self.is_discovering = True
        self.btn_search.config(state=tk.DISABLED)
        status_query = query if query else ", ".join(inc_kws)
        self.lbl_status.config(text=f"Status: Discovering candidates for '{status_query}'...")
        if hasattr(self, "txt_diagnostics"):
            self.txt_diagnostics.config(state=tk.NORMAL)
            self.txt_diagnostics.delete("1.0", tk.END)
            self.txt_diagnostics.insert(tk.END, f"Discovering candidates for '{status_query}'...\n")
            self.txt_diagnostics.config(state=tk.DISABLED)

        # Clear tree
        for item in self.tree.get_children():
            self.tree.delete(item)

        thread = threading.Thread(
            target=self._worker_discover_task,
            args=(
                query,
                self.var_yahoo.get(),
                self.var_msn.get(),
                target_yahoo,
                target_msn,
                max_cands,
                inc_kws,
                inc_mode,
                exc_kws,
                do_supabase_check
            ),
            daemon=True
        )
        thread.start()
        self.after(100, self._poll_discovery_queue)

    def _safe_queue_put(self, item):
        """Safely enqueues a message for the UI thread, ignoring puts if cancelled or closing."""
        if hasattr(self, "cancel_event") and self.cancel_event.is_set():
            return
        try:
            self.queue.put_nowait(item)
        except Exception:
            pass

    def _worker_discover_task(
        self,
        query: str,
        inc_yahoo: bool,
        inc_msn: bool,
        target_yahoo: Optional[int],
        target_msn: Optional[int],
        max_cands: Optional[int],
        inc_kws: List[str],
        inc_mode: str,
        exc_kws: List[str],
        do_supabase_check: bool
    ):
        try:
            if self.cancel_event.is_set():
                return
            snapshot = None
            if do_supabase_check:
                self._safe_queue_put(("STATUS", "Connecting to Supabase (read-only) and fetching accessible article URLs..."))
                if self._url_checker_override is not None:
                    checker = self._url_checker_override
                else:
                    cfg = self._supabase_config_override if self._supabase_config_override is not None else load_supabase_config()
                    client = SupabaseClient(config=cfg)
                    checker = SupabaseUrlChecker(client=client)

                if self.cancel_event.is_set():
                    return

                snapshot = (checker.fetch_accessible_snapshot() if self._url_checker_override is not None
                            else checker.fetch_accessible_snapshot(cancel_event=self.cancel_event))

                if self.cancel_event.is_set():
                    return

                if not snapshot.is_verified_accessible:
                    params = {
                        "query": query,
                        "inc_yahoo": inc_yahoo,
                        "inc_msn": inc_msn,
                        "target_yahoo": target_yahoo,
                        "target_msn": target_msn,
                        "max_cands": max_cands,
                        "inc_kws": inc_kws,
                        "inc_mode": inc_mode,
                        "exc_kws": exc_kws
                    }
                    self._safe_queue_put(("SNAPSHOT_FAILED", snapshot.error_message or "Supabase retrieval failed", params))
                    return
                else:
                    self._safe_queue_put(("STATUS", f"Loaded {snapshot.valid_urls_loaded} accessible Supabase URL(s). Discovering new candidates..."))
            else:
                self._safe_queue_put(("STATUS", "Discovering candidates (unchecked discovery)..."))

            if self.cancel_event.is_set():
                return

            history = CollectionHistory(self.output_root)
            local_index = history.index()
            discoverer = CandidateDiscoverer()
            cands = discoverer.discover(
                query=query,
                include_yahoo=inc_yahoo,
                include_msn=inc_msn,
                target_yahoo=target_yahoo,
                target_msn=target_msn,
                max_candidates=max_cands if max_cands is not None else 20,
                include_keywords=inc_kws,
                include_keyword_mode=inc_mode,
                exclude_keywords=exc_kws,
                supabase_snapshot=snapshot,
                http_fetcher=self._http_fetcher_override,
                cancel_event=self.cancel_event,
                local_index=local_index
            )

            if self.cancel_event.is_set():
                return

            if history.warnings:
                discoverer.last_diagnostics.local_history_warnings = list(dict.fromkeys(history.warnings))
            self._safe_queue_put(("DONE", cands, query, discoverer.last_diagnostics))
        except Exception as e:
            if not self.cancel_event.is_set():
                self._safe_queue_put(("ERROR", str(e)))

    def _start_unchecked_discovery(self, params: Dict[str, Any]):
        """Starts an explicit unchecked discovery fallback after snapshot retrieval failure."""
        self.cancel_event.clear()
        self.is_discovering = True
        self.btn_search.config(state=tk.DISABLED)
        status_query = params["query"] if params["query"] else ", ".join(params["inc_kws"])
        self.lbl_status.config(text=f"Status: Discovering candidates (unchecked fallback) for '{status_query}'...")
        if hasattr(self, "txt_diagnostics"):
            self.txt_diagnostics.config(state=tk.NORMAL)
            self.txt_diagnostics.delete("1.0", tk.END)
            self.txt_diagnostics.insert(tk.END, f"Starting unchecked discovery for '{status_query}' (database verification disabled)...\n")
            self.txt_diagnostics.config(state=tk.DISABLED)

        for item in self.tree.get_children():
            self.tree.delete(item)

        thread = threading.Thread(
            target=self._worker_discover_task,
            args=(
                params["query"],
                params["inc_yahoo"],
                params["inc_msn"],
                params["target_yahoo"],
                params["target_msn"],
                params["max_cands"],
                params["inc_kws"],
                params["inc_mode"],
                params["exc_kws"],
                False  # do_supabase_check = False
            ),
            daemon=True
        )
        thread.start()
        self.after(100, self._poll_discovery_queue)

    def _poll_discovery_queue(self):
        try:
            if not self.winfo_exists():
                return
        except Exception:
            return

        if self.cancel_event.is_set():
            return

        try:
            while True:
                msg = self.queue.get_nowait()
                msg_type = msg[0]

                if msg_type == "STATUS":
                    status_text = msg[1]
                    self.lbl_status.config(text=f"Status: {status_text}")

                elif msg_type == "SNAPSHOT_FAILED":
                    _, err_msg, params = msg
                    self.is_discovering = False
                    self.btn_search.config(state=tk.NORMAL)
                    self.lbl_status.config(text="Status: Supabase URL snapshot retrieval failed.")
                    if hasattr(self, "txt_diagnostics"):
                        self.txt_diagnostics.config(state=tk.NORMAL)
                        self.txt_diagnostics.delete("1.0", tk.END)
                        self.txt_diagnostics.insert(
                            tk.END,
                            f"Supabase Verification Error:\n{err_msg}\n\n"
                            "Discovery halted because a complete accessible snapshot was not retrieved."
                        )
                        self.txt_diagnostics.config(state=tk.DISABLED)

                    proceed = messagebox.askyesno(
                        "Supabase Verification Failed",
                        f"Could not retrieve existing article URLs from Supabase:\n\n{err_msg}\n\n"
                        "Do you want to proceed with UNCHECKED discovery?\n\n"
                        "• YES: Run unchecked discovery (every candidate will be marked as 'Unverified', and targets will NOT be confirmed in database).\n"
                        "• NO: Cancel discovery and keep current settings."
                    )
                    if proceed:
                        self._start_unchecked_discovery(params)
                    return

                elif msg_type == "DONE":
                    if len(msg) >= 4:
                        _, cands, query, diagnostics = msg
                    else:
                        _, cands, query = msg
                        diagnostics = None
                    self.discovered_candidates = cands
                    valid_dates = sorted([c.publication_date[:10] for c in cands if c.publication_date])
                    if valid_dates:
                        earliest = valid_dates[0]
                        latest = valid_dates[-1]
                        if earliest == latest:
                            date_msg = f" Available dates in this search: {earliest}."
                        else:
                            date_msg = f" Available dates in this search: {earliest} to {latest}."
                    else:
                        date_msg = ""

                    is_cancelled = (diagnostics and diagnostics.overall_termination == "cancelled")
                    is_blocked = (diagnostics and diagnostics.overall_termination == "http_blocked")
                    is_verified = (diagnostics and diagnostics.db_verification_status in ("complete", "empty"))

                    if is_cancelled:
                        status_summary = f"Discovery cancelled. {len(cands)} partial candidate article(s) collected."
                    elif is_blocked:
                        status_summary = f"Search blocked (HTTP 403/429). {len(cands)} partial candidate article(s) collected."
                    elif is_verified:
                        conf_total = (diagnostics.yahoo.confirmed_new_candidates + diagnostics.msn.confirmed_new_candidates) if diagnostics else len(cands)
                        status_summary = f"Discovered {len(cands)} candidate article(s) ({conf_total} new relative to accessible Supabase URLs; not yet inserted into database)."
                    else:
                        status_summary = f"Discovered {len(cands)} candidate article(s) (Unverified; database uniqueness not checked)."

                    self.lbl_status.config(text=f"Status: {status_summary}{date_msg}")

                    if hasattr(self, "txt_diagnostics"):
                        self.txt_diagnostics.config(state=tk.NORMAL)
                        self.txt_diagnostics.delete("1.0", tk.END)
                        if diagnostics:
                            self.txt_diagnostics.insert(tk.END, diagnostics.format_multiline_report())
                        else:
                            self.txt_diagnostics.insert(tk.END, "Discovery Diagnostics: No diagnostics recorded.")
                        self.txt_diagnostics.config(state=tk.DISABLED)

                    self.btn_search.config(state=tk.NORMAL)
                    self.is_discovering = False

                    # Populate treeview
                    self.preview_candidates = {str(i): candidate for i, candidate in enumerate(cands)}
                    for item in self.tree.get_children():
                        self.tree.delete(item)

                    for i, c in enumerate(cands):
                        pub_str = c.publication_date[:10] if c.publication_date else "N/A"
                        db_label = "New" if c.db_status == "db_verified_new" else "Unverified"
                        self.tree.insert("", tk.END, iid=str(i), values=(
                            "[X]",
                            c.platform,
                            db_label,
                            c.title,
                            pub_str,
                            c.source_domain,
                            c.url,
                            (c.provenance.configuration.keyword or "(NULL)") if c.provenance else "(NULL)",
                        ))
                    return

                elif msg_type == "ERROR":
                    _, err = msg
                    self.lbl_status.config(text="Status: Discovery error")
                    if hasattr(self, "txt_diagnostics"):
                        self.txt_diagnostics.config(state=tk.NORMAL)
                        self.txt_diagnostics.delete("1.0", tk.END)
                        self.txt_diagnostics.insert(tk.END, f"Discovery Error:\n{err}")
                        self.txt_diagnostics.config(state=tk.DISABLED)
                    self.btn_search.config(state=tk.NORMAL)
                    self.is_discovering = False
                    messagebox.showerror("Discovery Error", f"Failed to discover candidates:\n{err}")
                    return
        except queue.Empty:
            pass

        if self.is_discovering and not self.cancel_event.is_set():
            try:
                if self.winfo_exists():
                    self.after(100, self._poll_discovery_queue)
            except Exception:
                pass

    def _on_import_clicked(self):
        selected_candidates = []
        for item in self.tree.get_children():
            vals = self.tree.item(item, "values")
            if vals[0] == "[X]":
                selected_candidates.append(self.preview_candidates.get(item, vals[6]))

        if not selected_candidates:
            messagebox.showwarning("No Selection", "Please select at least one candidate article to import.")
            return

        # The dialog's controls may have changed since these rows were fetched.
        query = next((candidate.provenance.configuration.query or "" for candidate in selected_candidates
                      if isinstance(candidate, CandidateArticle) and candidate.provenance), "")
        if all(isinstance(candidate, str) for candidate in selected_candidates):
            query = self.ent_query.get().strip()
        if self.on_import_callback:
            self.on_import_callback(selected_candidates, query)

        self.destroy()

    def _on_close_dialog(self):
        """Safely handles window closure while discovery worker may be active."""
        if self.is_discovering:
            if not messagebox.askyesno("Discovery in Progress", "Candidate discovery is currently in progress. Are you sure you want to cancel and close?"):
                return
            self.cancel_event.set()
        self.is_discovering = False
        self.destroy()


def main():
    """Main launcher entry point for the GUI application."""
    root = tk.Tk()
    app = CollectionApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()

