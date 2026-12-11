"""
Supabase Upload & Dry Run GUI Dialogs (Step 29).
Provides configuration inputs, read-only dry run preview, optional user authentication,
and explicit double-confirmation before triggering direct Supabase upload.
"""
from pathlib import Path
from queue import Empty, Queue
from threading import Event, Thread
from uuid import uuid4
import tkinter as tk
from tkinter import ttk, messagebox, scrolledtext, filedialog
from typing import Optional, Callable

from src.integrations.supabase.config import SupabaseClientConfig, load_supabase_config, save_supabase_client_config, sanitize_client_key
from src.integrations.supabase.exporter import SupabaseCSVExporter
from src.integrations.supabase.client import SupabaseClient
from src.integrations.supabase.uploader import SupabaseUploader, UploadDryRunResult, UploadExecutionSummary
from src.integrations.supabase.models import SupabaseStagingDataset


class SupabaseUploadSummaryDialog(tk.Toplevel):
    """
    Dialog presenting the final upload execution summary report.
    """
    def __init__(self, parent: tk.Widget, summary: UploadExecutionSummary):
        super().__init__(parent)
        self.title("Supabase Direct Upload - Execution Summary")
        self.geometry("650x550")
        self.minsize(500, 400)
        self.transient(parent)
        self.grab_set()

        self._build_ui(summary)

    def _build_ui(self, summary: UploadExecutionSummary):
        frame = ttk.Frame(self, padding="15")
        frame.pack(fill=tk.BOTH, expand=True)

        lbl_header = ttk.Label(
            frame,
            text="Supabase Direct Upload - Execution Summary",
            font=("Segoe UI", 12, "bold")
        )
        lbl_header.pack(anchor=tk.W, pady=(0, 10))

        txt_area = scrolledtext.ScrolledText(frame, font=("Consolas", 10), wrap=tk.WORD)
        txt_area.pack(fill=tk.BOTH, expand=True, pady=(0, 10))
        txt_area.insert(tk.END, summary.format_summary_text())
        txt_area.configure(state="disabled")

        btn_close = ttk.Button(frame, text="Close", command=self.destroy)
        btn_close.pack(anchor=tk.E)


class SupabaseUploadDialog(tk.Toplevel):
    """
    Dialog for configuring Supabase connection, running read-only dry runs,
    authenticating users, and launching explicit direct uploads.
    """
    def __init__(
        self,
        parent: tk.Widget,
        dataset: SupabaseStagingDataset,
        on_start_upload: Callable[[SupabaseClientConfig, UploadDryRunResult], None]
    ):
        super().__init__(parent)
        self.title("Upload Dataset to Supabase (Step 29)")
        self.geometry("680x620")
        self.minsize(600, 500)
        self.transient(parent)
        self.grab_set()

        self.dataset = dataset
        self.on_start_upload = on_start_upload
        self.current_config = load_supabase_config()
        self.client = SupabaseClient(config=self.current_config)
        self.uploader = SupabaseUploader(client=self.client)

        self.latest_dry_run_result: Optional[UploadDryRunResult] = None

        self._results = Queue()
        self._cancel = Event()
        self._revision = 0
        self._build_ui()
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    def _build_ui(self):
        main_frame = ttk.Frame(self, padding="15")
        main_frame.pack(fill=tk.BOTH, expand=True)

        # 1. Connection Config Frame
        lf_config = ttk.LabelFrame(main_frame, text="1. Supabase Connection Settings", padding="10")
        lf_config.pack(fill=tk.X, pady=(0, 10))

        ttk.Label(lf_config, text="Supabase URL:").grid(row=0, column=0, sticky=tk.W, pady=2)
        self.project_var = tk.StringVar(value=self.current_config.supabase_url)
        self.entry_url = ttk.Entry(lf_config, width=50, textvariable=self.project_var)
        self.entry_url.grid(row=0, column=1, sticky=tk.EW, pady=2, padx=(5, 0))

        ttk.Label(lf_config, text="Publishable / Anon Key:").grid(row=1, column=0, sticky=tk.W, pady=2)
        self.key_var = tk.StringVar(value=self.current_config.supabase_anon_key)
        self.entry_key = ttk.Entry(lf_config, width=50, show="*", textvariable=self.key_var)
        self.entry_key.grid(row=1, column=1, sticky=tk.EW, pady=2, padx=(5, 0))

        self.var_save_config = tk.BooleanVar(value=True)
        chk_save = ttk.Checkbutton(lf_config, text="Save connection parameters locally (excludes tokens/passwords)", variable=self.var_save_config)
        chk_save.grid(row=2, column=1, sticky=tk.W, pady=(5, 0), padx=(5, 0))

        lf_config.columnconfigure(1, weight=1)

        # 2. Authentication (Optional) Frame
        lf_auth = ttk.LabelFrame(main_frame, text="2. User Authentication (Optional)", padding="10")
        lf_auth.pack(fill=tk.X, pady=(0, 10))

        ttk.Label(lf_auth, text="Email:").grid(row=0, column=0, sticky=tk.W, pady=2)
        self.entry_email = ttk.Entry(lf_auth, width=30)
        self.entry_email.grid(row=0, column=1, sticky=tk.W, pady=2, padx=(5, 10))

        ttk.Label(lf_auth, text="Password:").grid(row=0, column=2, sticky=tk.W, pady=2)
        self.entry_pass = ttk.Entry(lf_auth, width=20, show="*")
        self.entry_pass.grid(row=0, column=3, sticky=tk.W, pady=2, padx=(5, 10))

        btn_login = ttk.Button(lf_auth, text="Log In", command=self._on_login_clicked)
        btn_login.grid(row=0, column=4, sticky=tk.W, pady=2)

        self.lbl_auth_status = ttk.Label(lf_auth, text="Role: anon (Unauthenticated)", font=("Segoe UI", 9, "italic"))
        self.lbl_auth_status.grid(row=1, column=0, columnspan=5, sticky=tk.W, pady=(5, 0))

        # 3. Read-Only Dry Run Frame
        lf_dry = ttk.LabelFrame(main_frame, text="3. Pre-Upload Dry Run Analysis", padding="10")
        lf_dry.pack(fill=tk.BOTH, expand=True, pady=(0, 10))

        self.btn_dry_run = ttk.Button(lf_dry, text="Run Read-Only Dry Run", command=self._on_dry_run_clicked)
        self.btn_dry_run.pack(anchor=tk.W, pady=(0, 5))

        self.txt_dry_output = scrolledtext.ScrolledText(lf_dry, font=("Consolas", 9), height=10)
        self.txt_dry_output.pack(fill=tk.BOTH, expand=True)
        self.txt_dry_output.insert(tk.END, "Click 'Run Read-Only Dry Run' to verify connection and analyze article conflict cases.")
        self.txt_dry_output.configure(state="disabled")

        # 4. Action Frame
        f_actions = ttk.Frame(main_frame)
        f_actions.pack(fill=tk.X)

        self.btn_upload = ttk.Button(
            f_actions,
            text="Upload to Supabase...",
            state="disabled",
            command=self._on_upload_clicked
        )
        self.btn_upload.pack(side=tk.RIGHT, padx=(5, 0))

        self.btn_export_ready = ttk.Button(f_actions, text="Export verified insert CSVs...",
                                           state="disabled", command=self._export_ready)
        self.btn_export_ready.pack(side=tk.LEFT)
        ttk.Button(f_actions, text="Cancel", command=self._on_close).pack(side=tk.RIGHT)
        self.project_var.trace_add("write", self._connection_changed)
        self.key_var.trace_add("write", self._connection_changed)

    def _invalidate_preview(self):
        self._revision += 1
        self.latest_dry_run_result = None
        self.btn_upload.configure(state="disabled")
        self.btn_export_ready.configure(state="disabled")

    def _connection_changed(self, *_):
        self._invalidate_preview()
        self.current_config.auth_token = None
        self.client.auth_token = None
        self.lbl_auth_status.configure(text="Role: anon (connection changed)")

    def _sync_config_from_inputs(self) -> SupabaseClientConfig:
        self.current_config.supabase_url = self.entry_url.get().strip()
        self.current_config.supabase_anon_key = sanitize_client_key(self.entry_key.get())
        return self.current_config

    def _on_close(self):
        self._cancel.set()
        self.destroy()

    def _on_login_clicked(self):
        config = self._sync_config_from_inputs()
        if not config.is_configured():
            messagebox.showerror("Configuration Error", "Please provide a valid Supabase URL and Publishable / Anon Key.", parent=self)
            return

        email = self.entry_email.get().strip()
        password = self.entry_pass.get()

        if not email or not password:
            messagebox.showerror("Login Error", "Please enter email and password.", parent=self)
            return

        self._invalidate_preview()
        try:
            self.client.login(email, password)
            self.lbl_auth_status.configure(text=f"Authenticated as: {email} (role: authenticated)")
            messagebox.showinfo("Login Success", f"Successfully authenticated as {email}.", parent=self)
        except Exception as ex:
            self.lbl_auth_status.configure(text="Role: anon (Login Failed)")
            messagebox.showerror("Authentication Failed", str(ex), parent=self)

    def _set_dry_text(self, text):
        self.txt_dry_output.configure(state="normal")
        self.txt_dry_output.delete("1.0", tk.END)
        self.txt_dry_output.insert(tk.END, text)
        self.txt_dry_output.configure(state="disabled")

    def _on_dry_run_clicked(self):
        config = self._sync_config_from_inputs()
        if not config.is_configured():
            messagebox.showerror("Configuration Error", "Enter a Supabase project URL and publishable or anon key.", parent=self)
            return
        self._invalidate_preview()
        revision = self._revision
        client = SupabaseClient(config=config.model_copy(deep=True))
        dataset = self.dataset.model_copy(deep=True)
        self.btn_dry_run.configure(state="disabled")
        self._set_dry_text("Reading all RLS-visible article metadata with keyset pagination...")

        def work():
            try:
                result = SupabaseUploader(client).run_dry_run(dataset, cancel_event=self._cancel)
                self._results.put((revision, result, None))
            except Exception as exc:
                self._results.put((revision, None, type(exc).__name__))

        Thread(target=work, daemon=True).start()
        self.after(50, self._poll_dry_run)

    def _poll_dry_run(self):
        try:
            revision, result, error = self._results.get_nowait()
        except Empty:
            self.after(50, self._poll_dry_run)
            return
        self.btn_dry_run.configure(state="normal")
        if revision != self._revision:
            self._set_dry_text("Connection changed. Run a fresh read-only dry run.")
        elif error:
            self._set_dry_text(f"Dry run failed ({error}).")
        else:
            self._show_dry_result(result)

    def _show_dry_result(self, result):
        self.latest_dry_run_result = result
        lines = [
            "READ-ONLY UPLOAD PREFLIGHT",
            f"Snapshot: {result.snapshot_status} | Records examined: {result.snapshot_records_examined} (RLS-visible)",
            f"Read access: {result.read_access_verified} | Role: {result.active_role}",
            result.write_access_note,
            "",
            f"A. Eligible new articles: {result.article_case_a_inserts}",
            f"B. Verified existing articles with comments withheld: {result.article_case_b_links}",
            f"C. Changed or insufficient content evidence: {result.article_case_c_warnings}",
            f"D. Ambiguous identity or global hash conflict: {result.article_case_d_blocks}",
        ]
        lines.extend(f"Staging ID {id_} | {result.article_cases.get(id_, '')} | {detail}"
                     for id_, detail in result.article_conflict_messages.items())
        if result.error_message:
            lines.append(result.error_message)
        self._set_dry_text("\n".join(lines))
        state = "normal" if result.can_proceed and self.uploader.is_current(self.dataset, result) else "disabled"
        self.btn_upload.configure(state=state)
        self.btn_export_ready.configure(state=state)

    def _export_ready(self):
        try:
            subset = self.uploader.upload_ready_subset(self.dataset, self.latest_dry_run_result)
        except ValueError as exc:
            messagebox.showerror("Export unavailable", str(exc), parent=self)
            return
        if not subset.articles:
            return
        base = filedialog.askdirectory(parent=self, title="Select location for verified insert CSVs")
        if base:
            folder = Path(base) / f"upload-ready-{uuid4().hex[:10]}"
            try:
                SupabaseCSVExporter.export(subset, output_dir=str(folder))
            except OSError as exc:
                messagebox.showerror("Export failed", str(exc), parent=self)
                return
            messagebox.showinfo("Verified insert subset saved",
                                f"Saved {len(subset.articles)} articles and {len(subset.comments)} comments to {folder}.\n\n"
                                "The article CSV includes keyword and source_type.",
                                parent=self)

    def _on_upload_clicked(self):
        if (not self.latest_dry_run_result or not self.latest_dry_run_result.can_proceed
                or not self.uploader.is_current(self.dataset, self.latest_dry_run_result)):
            messagebox.showerror("Upload Error", "Dry run must be executed and pass before uploading.", parent=self)
            return

        config = self._sync_config_from_inputs()

        subset = self.uploader.upload_ready_subset(self.dataset, self.latest_dry_run_result)
        art_count = len(subset.articles)
        cmt_count = len(subset.comments)
        confirm = messagebox.askyesno(
            "Confirm Supabase Direct Upload",
            f"Are you sure you want to execute direct upload to Supabase?\n\n"
            f"Up to {art_count} new articles and {cmt_count} dependent comments are eligible.\n"
            f"Supabase URL: {config.supabase_url}\n"
            f"Role: {self.latest_dry_run_result.active_role}\n\n"
            f"This action will modify the public.articles and public.comments tables on Supabase.",
            parent=self
        )

        if confirm:
            if self.var_save_config.get():
                try:
                    save_supabase_client_config(config)
                except Exception:
                    pass

            dry_run = self.latest_dry_run_result
            self.destroy()
            self.on_start_upload(config, dry_run)
