"""
alr.ui.desktop.review_app
========================

Standalone Review application. A separate window (launched from the main app's
"Open Review Tool" button, or run on its own via ``review_main.py``) with three
tabs:

  1. Storage Spaces  - recognize DataAnalyzeManager storage spaces under a chosen
     folder (complete/partial), link them into the SQLite DB, run DOI/metadata
     and publication-classification enrichment, and import download-log data.
  2. Documents       - the existing editable document review (ReviewDataView).
  3. Overviews       - build custom overviews (field-picker + filters) and export.
"""

import csv
import json
import os
import tkinter as tk
from pathlib import Path
from tkinter import ttk, filedialog, messagebox
from datetime import datetime as dt 
from alr.ui.desktop.review_view import ReviewDataView, open_path, resolve_doc_target_path
from alr.common import crash_logger
# Shared UI plumbing (progress dialog, threaded runner, scrollable tabs) lives in
# _async so the main window and this tool stay in lock-step. ProgressDialog is
# re-exported here for backward compatibility.
from alr.ui.desktop._async import ProgressDialog, run_threaded, make_scrollable_tab  # noqa: F401
from alr.common.sql_store import (
    AnalyzedDataStore, sync_storage_to_sql, COLUMNS,
    INTRO_SECTION_COLUMNS, RESCON_SECTION_COLUMNS, sanitize_column_name,
    set_default_search_root as set_sql_search_root,
)

from alr.common.document_inspector import (
    SEARCH_MODES,
    assemble_document_view,
    document_filename,
    find_pdf,
    find_registry_documents,
    is_storage_space,
    load_space_payloads,
    lookup_sql_documents,
    missing_after_merge,
    search_pdf_recursive,
)
from alr.common.sql_store import (
    AnalyzedDataStore, sync_storage_to_sql, COLUMNS,
    set_default_search_root as set_sql_search_root,
)
from alr.common.storage_scanner import detect_storage_spaces, find_download_logs
from alr.common.file_manager import ALR_overviews_folder
from alr.common.LLM_Config import get_stored_api_key
from alr.ui.desktop.review_view import ReviewDataView, open_path

# Sensible default columns to show pre-checked in the overview builder.
DEFAULT_OVERVIEW_FIELDS = [
    "title", "filename", "publication_year",
    "classification", "abstract_classification", "first_author", "doi_link",
    "research_areas", "source_folder",
]

DEFAULT_TICKED_SQL_COLUMNS = [
    "uuid",
    "title",
    "filename",
    "research_problem",
    "objective",
    "methodology",
    "conclusion",
    "results",
    "research_areas",
    "key_concepts",
    *INTRO_SECTION_COLUMNS.values(),
    *RESCON_SECTION_COLUMNS.values(),
    "doi_link",
    "publisher",
    "container",
    "publication_year",
    "authors",
    "first_author",
    "evaluation_score",
    "intro_evaluation_score",
    "rescon_evaluation_score",
    "source_folder",
]

DEFAULT_VECTOR_COLUMNS = [
    "title",
    "research_problem",
    "objective",
    "methodology",
    "conclusion",
    "results",
    "research_areas",
    "key_concepts",
    *INTRO_SECTION_COLUMNS.values(),
    *RESCON_SECTION_COLUMNS.values(),
]


def nl_to_overview_spec(description, fields):
    """
    Turn a plain-English overview request into a spec dict via the LLM:
    {"fields": [...], "group_by": <col|None>, "filters": {...}}.
    Only known columns/filters are kept.
    """
    import json
    import re
    from alr.common.llm_utils import llm_call

    sys_prompt = (
        "You convert a user's request into a JSON spec for an overview over a table of "
        "analyzed research publications. Respond with ONLY a JSON object of the form "
        '{"fields": ["col", ...], "group_by": "col or null", '
        '"filters": {"publication_year": "",  "research_area": "", "source_folder": "", "topic": ""}}. '
        f"Valid columns are: {', '.join(fields)}. "
        "Use group_by (a single column) when the user asks for a count/summary/distribution; "
        "otherwise set it to null and choose relevant fields. The 'topic' filter matches a "
        "classification topic (e.g. 'Large Language Models') against the title/abstract tags. "
        "Leave a filter empty if not requested. Do not invent columns."
    )
    resp = llm_call(description, sys_prompt, "b")
    match = re.search(r"\{.*\}", resp or "", re.DOTALL)
    spec = json.loads(match.group(0) if match else resp)

    valid = set(fields)
    spec["fields"] = [c for c in (spec.get("fields") or []) if c in valid]
    gb = spec.get("group_by")
    spec["group_by"] = gb if gb in valid else None
    spec["filters"] = {k: v for k, v in (spec.get("filters") or {}).items()
                       if k in ("publication_year",  "research_area", "source_folder", "topic") and v}
    return spec


# ---------------------------------------------------------------------------
# Data Files tab — discovery / merge helpers (pure functions, no Tk).
# ---------------------------------------------------------------------------

# Ordered categories, each identified separately in the Data Files tab.
DATA_FILE_CATEGORIES = (
    "Publication classification",
    "DOI metadata",
    "Processed registry",
    "Failed registry",
    "Abstract log",
    "Introduction log",
    "Results/Conclusion log",
    "Evaluation",
)

# Columns that are never classification topics when summarising true tags.
_NON_TOPIC_COLS = {
    "filename", "title", "uuid", "file_name", "original_uuid",
    "count", "content", "__source_file", "result", "score",
}


def _df_truthy(val) -> bool:
    """True for affirmative classification cells (bool / 1 / 'True' / 'yes')."""
    if val is None:
        return False
    if isinstance(val, bool):
        return val
    text = str(val).strip().lower()
    return text in ("true", "1", "1.0", "yes", "y", "t")


def discover_space_data_files(manager) -> dict:
    """
    Return an ordered ``{category: [file paths]}`` mapping for one storage space
    (a DataAnalyzeManager). Only files that exist are listed. Categories mirror
    the on-disk enrichment/log layout so each kind can be identified separately.
    """
    import glob

    folder = str(manager.folder)
    cls = getattr(manager, "classification_subfolder",
                  os.path.join(folder, "Publication_Classification_Files"))
    doi = getattr(manager, "doi_metadata_subfolder",
                  os.path.join(folder, "DOI_Metadata_Files"))

    def _existing(paths):
        return [p for p in paths if p and os.path.exists(p)]

    files = {c: [] for c in DATA_FILE_CATEGORIES}
    files["Publication classification"] = sorted(
        glob.glob(os.path.join(str(cls), "*_Classification.xlsx")))
    files["DOI metadata"] = sorted(
        glob.glob(os.path.join(str(doi), "*_DOI_Metadata.xlsx")))
    files["Processed registry"] = _existing([str(manager.excel_success)])
    files["Failed registry"] = _existing([str(manager.excel_failed)])
    files["Abstract log"] = _existing([str(manager.AD_Abstract_log_path)])
    files["Introduction log"] = _existing([str(manager.AD_Intro_log_path)])
    files["Results/Conclusion log"] = _existing([getattr(manager, "AD_ResCon_log_path", None)])
    ev = glob.glob(os.path.join(folder, "Abstract_DB", "Abstract_Overview_folder",
                                "*_Abstract_Eval_Overview.xlsx"))
    ev += glob.glob(os.path.join(folder, "Introduction_DB", "*_Introduction_Eval_Overview.xlsx"))
    files["Evaluation"] = sorted(ev)
    return files


def data_file_type_key(path) -> str:
    """
    Fine-grained 'same type' key for a data file, used to group files that may
    safely merge together. Strips a leading date prefix from the filename stem,
    e.g. '2025-06-12_Title_Classification.xlsx' -> 'Title_Classification', while
    single, undated files (Processed_file_registry, Abstract_log, …) keep theirs.
    """
    import re
    stem = os.path.splitext(os.path.basename(str(path)))[0]
    stem = re.sub(r"^\d{4}-\d{2}-\d{2}[_-]", "", stem)
    stem = re.sub(r"^\d{8}[_-]", "", stem)
    return stem


def _read_table(path):
    """Read the primary per-document sheet of a workbook as a DataFrame."""
    import pandas as pd
    try:
        xls = pd.ExcelFile(path)
        for pref in ("Overview", "Summary_Main"):
            if pref in xls.sheet_names:
                return pd.read_excel(xls, sheet_name=pref)
        return pd.read_excel(xls, sheet_name=xls.sheet_names[0])
    except Exception:
        return pd.read_excel(path)


def pick_key_column(df):
    """Pick the per-document key column (UUID > File_Name > filename), or None."""
    lower = {str(c).strip().lower(): c for c in df.columns}
    for cand in ("uuid", "file_name", "filename"):
        if cand in lower:
            return lower[cand]
    return None


def merge_data_files(paths):
    """
    Merge several same-type workbooks into one per-document table: concatenate
    (oldest -> newest) and keep the newest row per document key, so repeated
    dated runs collapse to one row each -- the SQL-like shape. Adds a
    ``__source_file`` column. Returns a (possibly empty) DataFrame with string
    column names.
    """
    import pandas as pd
    frames = []
    for p in sorted(paths, key=lambda x: os.path.getmtime(x)):
        try:
            df = _read_table(p).copy()
        except Exception:
            continue
        df["__source_file"] = os.path.basename(str(p))
        frames.append(df)
    if not frames:
        return pd.DataFrame()
    merged = pd.concat(frames, ignore_index=True, sort=False)
    merged.columns = [str(c) for c in merged.columns]
    key = pick_key_column(merged)
    if key is not None:
        merged = merged.drop_duplicates(subset=[key], keep="last").reset_index(drop=True)
    return merged


def classification_topic_columns(df) -> list:
    """Columns of a classification table that represent topics (booleans)."""
    return [c for c in df.columns if str(c).strip().lower() not in _NON_TOPIC_COLS]


def classification_tags(row, topic_cols) -> str:
    """Comma-joined list of true topics for one classification row (SQL summary)."""
    return ", ".join(str(t) for t in topic_cols if _df_truthy(row.get(t)))


def sql_target_for_type(type_key):
    """
    Map a fine type key to how its merged data lands in SQL:
      ('metadata', None)      -> DOI/publication metadata (merge_metadata_workbook)
      ('classification', col) -> a classification summary column (fill-if-empty)
      ('sync', None)          -> reflected by syncing the space (registry/log/eval)
      ('skip', None)          -> not a per-document table (question-scored)
    """
    from alr.common.sql_store import sanitize_column_name

    low = type_key.lower()
    if low == "doi_metadata":
        return ("metadata", None)
    if low.endswith("classification"):
        if low == "title_classification":
            return ("classification", "classification")
        if low == "abstract_classification":
            return ("classification", "abstract_classification")
        if low == "question_scored_classification":
            return ("skip", None)
        base = type_key[: -len("_Classification")] if low.endswith("_classification") else type_key
        try:
            return ("classification", sanitize_column_name(base))
        except Exception:
            return ("skip", None)
    return ("sync", None)


class ReviewApp:
    """Builds the whole review tool inside a given Tk container (window)."""

    def __init__(self, container):
        self.container = container
        self.store = AnalyzedDataStore()
        self.spaces = []       # current StorageSpace list
        self.download_logs = []
        self._field_vars = {}  # column -> BooleanVar

        # The tabs are grouped into two functional categories. The outer
        # notebook holds the two category frames; each carries an inner notebook
        # with the tabs that belong to it:
        #   Import & Enrich  — bring storage spaces / data files into the review
        #                      database and prepare it (link, DOI, classify,
        #                      evaluate, import workbooks, merge data files, edit
        #                      section JSON).
        #   Review & Explore — read, query, report on and export what is in the
        #                      database (documents, inspector, raw browser,
        #                      overviews, guide).
        # Top bar: AI chat (with a document-data context picker).
        topbar = ttk.Frame(container)
        topbar.pack(fill="x", padx=8, pady=(6, 0))
        ttk.Button(topbar, text="AI Chat", command=self._open_ai_chat).pack(side="right")
        ttk.Label(topbar, text="Review Tool",
                  font=("TkDefaultFont", 11, "bold")).pack(side="left")

        # Live model-activity strip (shared monitor with the main tool).
        from alr.ui.desktop.activity_bar import ActivityBar
        act_wrap = ttk.LabelFrame(container, text="Model activity")
        act_wrap.pack(fill="x", padx=8, pady=(4, 0))
        self.activity_bar = ActivityBar(act_wrap)
        self.activity_bar.pack(fill="x")

        self.notebook = ttk.Notebook(container)
        self.notebook.pack(fill="both", expand=True, padx=6, pady=6)

        cat_import = ttk.Frame(self.notebook)
        self.notebook.add(cat_import, text="Import & Enrich")
        self.import_notebook = ttk.Notebook(cat_import)
        self.import_notebook.pack(fill="both", expand=True, padx=4, pady=4)

        cat_review = ttk.Frame(self.notebook)
        self.notebook.add(cat_review, text="Review & Explore")
        self.review_notebook = ttk.Notebook(cat_review)
        self.review_notebook.pack(fill="both", expand=True, padx=4, pady=4)

        # Import & Enrich
        self._build_spaces_tab(self.import_notebook)
        self._build_data_files_tab(self.import_notebook)
        self._build_section_editor_tab(self.import_notebook)

        # Review & Explore
        self._build_documents_tab(self.review_notebook)
        self._build_inspector_tab(self.review_notebook)
        self._build_database_tab(self.review_notebook)
        self._build_overviews_tab(self.review_notebook)
        self._build_vector_snapshot_tab(self.review_notebook)
        self._build_help_tab(self.review_notebook)

    def _open_ai_chat(self):
        """Open the AI chat with a document-data context picker (single or many
        documents, chosen attributes) sourced from the review database."""
        from alr.ui.desktop.chat_view import open_chat_window, DocumentContextController
        open_chat_window(self.container, title="AI Chat — Review",
                         context_controller=DocumentContextController(self.store))

    # ================================================================ Spaces
    def _build_spaces_tab(self, nb):
        tab = make_scrollable_tab(nb, "Storage Spaces")

        bar = ttk.Frame(tab)
        bar.pack(fill="x", padx=8, pady=6)
        ttk.Button(bar, text="Select folder…", command=self._scan_folder).pack(side="left")
        self.spaces_status = ttk.Label(bar, text="Select a folder to scan for storage spaces.")
        self.spaces_status.pack(side="left", padx=10)

        # Spaces table
        sp_frame = ttk.LabelFrame(tab, text="Recognized storage spaces")
        sp_frame.pack(fill="both", expand=True, padx=8, pady=4)
        cols = ("status", "registry", "abstracts", "pdfs", "path")
        self.spaces_tree = ttk.Treeview(sp_frame, columns=cols, show="headings", selectmode="browse", height=8)
        for c, w in (("status", 90), ("registry", 70), ("abstracts", 80), ("pdfs", 60), ("path", 460)):
            self.spaces_tree.heading(c, text=c.capitalize())
            self.spaces_tree.column(c, width=w, anchor="w")
        vsb = ttk.Scrollbar(sp_frame, orient="vertical", command=self.spaces_tree.yview)
        self.spaces_tree.configure(yscrollcommand=vsb.set)
        vsb.pack(side="right", fill="y")
        self.spaces_tree.pack(side="left", fill="both", expand=True)

        # Where to look for a document's analysis JSONs when the space itself
        # doesn't hold them (a common/combined DB holds the built databases but
        # no per-document analysis files). Linking fills the abstract /
        # Introduction / Results & Conclusion attribute columns from those
        # files, so without this such a space would link with empty attributes.
        # Shared with the main tool's "Enrichment JSON search root": both read
        # and write the same remembered value.
        sr = ttk.Frame(tab)
        sr.pack(fill="x", padx=8, pady=(4, 0))
        ttk.Label(sr, text="Analysis JSON search root (optional):").pack(side="left")
        self.search_root_var = tk.StringVar(value=self._load_saved_search_root())
        self.search_root_var.trace_add("write", lambda *_: self._apply_search_root())
        ttk.Entry(sr, textvariable=self.search_root_var, width=52).pack(side="left", padx=5)
        ttk.Button(sr, text="Browse…", command=self._browse_search_root).pack(side="left", padx=2)
        ttk.Button(sr, text="Clear",
                   command=lambda: self.search_root_var.set("")).pack(side="left", padx=2)
        ttk.Label(sr, text="— used when a space has no analysis JSONs of its own",
                  foreground="#666").pack(side="left", padx=6)
        self._apply_search_root()

        act = ttk.Frame(tab)
        act.pack(fill="x", padx=8, pady=4)
        ttk.Button(act, text="Link to database", command=self._link_selected).pack(side="left", padx=3)
        ttk.Button(act, text="Link ALL", command=self._link_all).pack(side="left", padx=3)
        ttk.Button(act, text="Extract DOI/metadata", command=self._doi_selected).pack(side="left", padx=3)
        ttk.Button(act, text="Classify (title + abstract)", command=self._classify_selected).pack(side="left", padx=3)
        ttk.Button(act, text="Evaluate data", command=self._evaluate_selected).pack(side="left", padx=3)
        ttk.Button(act, text="Open folder", command=self._open_selected_space).pack(side="right", padx=3)

        # Download logs & metadata workbooks
        dl_frame = ttk.LabelFrame(
            tab, text="Bibliographic workbooks (*_download_log / *_DOI_Metadata / publications_metadata .xlsx)")
        dl_frame.pack(fill="both", expand=True, padx=8, pady=4)
        self.logs_list = tk.Listbox(dl_frame, height=4)
        self.logs_list.pack(side="left", fill="both", expand=True, padx=(0, 4))
        ttk.Button(dl_frame, text="Import bibliographic data", command=self._import_download_log).pack(side="right", padx=4, pady=4)

    def _scan_folder(self):
        folder = filedialog.askdirectory(title="Select a folder to scan for storage spaces")
        if not folder:
            return

        found = {}

        def work(progress, should_cancel):
            progress(text=f"Scanning '{os.path.basename(folder)}' for storage spaces…")
            found["spaces"] = detect_storage_spaces(folder)
            progress(text="Looking for bibliographic workbooks…")
            found["logs"] = find_download_logs(folder)
            return len(found["spaces"])

        def on_success(_n):
            self.spaces = found.get("spaces", [])
            self.download_logs = found.get("logs", [])
            self.spaces_tree.delete(*self.spaces_tree.get_children())
            for i, s in enumerate(self.spaces):
                self.spaces_tree.insert("", "end", iid=str(i),
                                        values=(s.status, s.n_registry, s.n_abstracts, s.n_pdfs, s.path))
            self.logs_list.delete(0, tk.END)
            for log in self.download_logs:
                self.logs_list.insert(tk.END, str(log))
            n_complete = sum(1 for s in self.spaces if s.status == "complete")
            self.spaces_status.config(
                text=f"Found {len(self.spaces)} space(s) ({n_complete} complete, "
                     f"{len(self.spaces) - n_complete} partial); "
                     f"{len(self.download_logs)} bibliographic workbook(s).")

        self._run_threaded(work, "Scan for storage spaces", "found", on_success=on_success)

    def _selected_space(self):
        sel = self.spaces_tree.selection()
        if not sel:
            messagebox.showinfo("No selection", "Select a storage space first.")
            return None
        return self.spaces[int(sel[0])]

    def _run_threaded(self, work, title, result_word="processed", on_success=None):
        """
        Run a long pass on a background thread with a modal progress dialog.

        Thin wrapper over the shared :func:`alr.ui.desktop._async.run_threaded`
        (the same plumbing as the main window). The dialog stays modal here and a
        ``self.container._busy`` guard blocks a second pass; every pass ends by
        refreshing the views. ``on_success(count)`` runs on the main thread after
        an uncancelled, error-free completion (replacing the default result box).
        """
        run_threaded(self.container, work, title, result_word, on_success,
                     modal=True, after=self._refresh_all)

    # --- Analysis-JSON search root (shared with the main tool) --------------

    @staticmethod
    def _session_state_path():
        """The main tool's session cache — the search root is remembered there
        so setting it in either tool serves both."""
        from alr.common.file_manager import ALR_main_folder
        return Path(ALR_main_folder) / "ui_session_state.json"

    def _load_saved_search_root(self) -> str:
        try:
            path = self._session_state_path()
            if path.exists():
                state = json.loads(path.read_text(encoding="utf-8"))
                return str(state.get("search_root_var") or "")
        except Exception as e:  # noqa: BLE001 - a bad cache must not block the tool
            print(f"\n[{dt.now().strftime('%Y-%m-%d %H:%M:%S')}]:[Review] Could not read the saved search root: {e}")
        return ""

    def _apply_search_root(self):
        """Point the storage->SQL sync at the current root and remember it."""
        root = self.search_root_var.get().strip()
        set_sql_search_root(root)
        try:
            path = self._session_state_path()
            state = {}
            if path.exists():
                try:
                    state = json.loads(path.read_text(encoding="utf-8"))
                except Exception:  # noqa: BLE001 - rewrite a corrupt cache
                    state = {}
            if state.get("search_root_var", "") != root:
                state["search_root_var"] = root
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps(state, indent=2, default=str), encoding="utf-8")
        except Exception as e:  # noqa: BLE001 - remembering is best-effort
            print(f"\n[{dt.now().strftime('%Y-%m-%d %H:%M:%S')}]:[Review] Could not save the search root: {e}")

    def _browse_search_root(self):
        folder = filedialog.askdirectory(title="Select the analysis-JSON search root")
        if folder:
            self.search_root_var.set(str(Path(folder).resolve()))

    def _link_selected(self):
        s = self._selected_space()
        if not s:
            return

        def work(progress, should_cancel):
            name = os.path.basename(s.path)
            progress(text=f"Linking '{name}' into the database…")
            return sync_storage_to_sql(
                s.path, db_path=self.store.db_path,
                # Report the document AND which of its analyzed data is going in.
                progress_callback=lambda d, t, txt: progress(
                    done=d, total=t, text=f"[{name}] {txt}"))

        self._run_threaded(work, "Link to database", "linked")

    def _link_all(self):
        if not self.spaces:
            return

        def work(progress, should_cancel):
            total = 0
            n = len(self.spaces)
            for i, sp in enumerate(self.spaces, 1):
                if should_cancel():
                    break
                name = os.path.basename(sp.path)
                progress(done=i - 1, total=n, text=f"Linking '{name}'  ({i}/{n})…")
                # Keep the bar on the space count (one tick per space) and put
                # the per-document detail in the text.
                total += sync_storage_to_sql(
                    sp.path, db_path=self.store.db_path,
                    progress_callback=lambda d, t, txt, _i=i, _n=n, _name=name: progress(
                        done=_i - 1, total=_n,
                        text=f"[{_i}/{_n}] {_name} — {d}/{t}: {txt}"))
            progress(done=n, total=n)
            return total

        self._run_threaded(work, "Link ALL", "linked")

    def _doi_selected(self):
        s = self._selected_space()
        if not s:
            return
        from alr.data_analysis.doi_metadata import enrich_space_with_doi

        def work(progress, should_cancel):
            progress(text=f"Extracting DOI / metadata from PDFs in '{os.path.basename(s.path)}'…\n"
                          "This looks up Crossref/arXiv and may take a while.")
            return enrich_space_with_doi(s.path, db_path=self.store.db_path, should_cancel=should_cancel)

        self._run_threaded(work, "Extract DOI/metadata", "updated")

    def _classify_selected(self):
        s = self._selected_space()
        if not s:
            return
        if not get_stored_api_key("BlaBla Door"):
            messagebox.showwarning("API key required",
                                   "Publication classification needs a BlaBla Door API key. "
                                   "Set it in the main application (API Keys…) first.")
            return
        from alr.analysis_evaluation.publication_classification.classify_runner import (
            classify_space, classify_abstract_space,
        )

        def work(progress, should_cancel):
            # Make sure the space's documents exist in SQL first, otherwise
            # classification finds nothing to work on.
            progress(text=f"Syncing '{os.path.basename(s.path)}' into the database…")
            sync_storage_to_sql(s.path, db_path=self.store.db_path)

            progress(text="Classifying publications by title…")
            n = classify_space(
                s.path, db_path=self.store.db_path, should_cancel=should_cancel,
                progress_callback=lambda done, total: progress(
                    done=done, total=total, text=f"Classifying by title…  {done}/{total}"),
            )
            if should_cancel():
                return n
            progress(text="Classifying publications by abstract text…")
            n += classify_abstract_space(
                s.path, db_path=self.store.db_path, should_cancel=should_cancel,
                progress_callback=lambda done, total: progress(
                    done=done, total=total, text=f"Classifying by abstract…  {done}/{total}"),
            )
            return n

        self._run_threaded(work, "Classify publications", "classified")

    def _evaluate_selected(self):
        s = self._selected_space()
        if not s:
            return
        from alr.analysis_evaluation.data_evaluator import evaluate_space

        def work(progress, should_cancel):
            # Sync first so the evaluation scores land on existing SQL rows.
            progress(text=f"Syncing '{os.path.basename(s.path)}' into the database…")
            sync_storage_to_sql(s.path, db_path=self.store.db_path)
            progress(text="Evaluating analyzed data (section vs. abstract grounding)…")
            return evaluate_space(
                s.path, db_path=self.store.db_path, should_cancel=should_cancel,
                progress_callback=lambda done, total: progress(
                    done=done, total=total, text=f"Evaluating…  {done}/{total}"),
            )

        self._run_threaded(work, "Evaluate data", "evaluated")

    def _open_selected_space(self):
        s = self._selected_space()
        if s:
            open_path(s.path)

    def _import_download_log(self):
        """
        Merge the selected bibliographic workbook into the database. Download
        logs go through ``merge_download_log``; ``*_DOI_Metadata.xlsx`` and
        ``publications_metadata.xlsx`` files go through the wider
        ``merge_metadata_workbook`` (DOI/publisher/container/year/authors —
        fill-if-empty, matched by UUID or File_Name).
        """
        sel = self.logs_list.curselection()
        if not sel:
            messagebox.showinfo("No selection", "Select a workbook first.")
            return
        path = self.download_logs[sel[0]]

        def work(progress, should_cancel):
            import pandas as pd
            progress(text=f"Reading '{os.path.basename(str(path))}'…")
            df = pd.read_excel(path)
            progress(text="Merging bibliographic data into the database…")
            if "_download_log" in os.path.basename(str(path)).lower():
                return self.store.merge_download_log(df)
            return self.store.merge_metadata_workbook(df)

        self._run_threaded(work, "Import bibliographic data", "updated")

    # ============================================================= Documents
    def _build_documents_tab(self, nb):
        tab = make_scrollable_tab(nb, "Documents")
        self.review_view = ReviewDataView(tab)

    # ===================================================== Document Inspector
    def _build_inspector_tab(self, nb):
        tab = make_scrollable_tab(nb, "Document Inspector")

        top = ttk.LabelFrame(tab, text="Find a document (SQL first; the storage space fills whatever is missing)")
        top.pack(fill="x", padx=8, pady=6)

        row1 = ttk.Frame(top)
        row1.pack(fill="x", pady=3)
        ttk.Label(row1, text="Search by:").pack(side="left", padx=(6, 2))
        self.insp_mode_var = tk.StringVar(value=SEARCH_MODES[0])
        ttk.Combobox(row1, textvariable=self.insp_mode_var, values=list(SEARCH_MODES),
                     width=10, state="readonly").pack(side="left", padx=2)
        self.insp_search_entry = ttk.Entry(row1, width=52)
        self.insp_search_entry.pack(side="left", padx=4, fill="x", expand=True)
        self.insp_search_entry.bind("<Return>", lambda _e: self._inspector_search())
        ttk.Button(row1, text="Search", command=self._inspector_search).pack(side="left", padx=4)

        row2 = ttk.Frame(top)
        row2.pack(fill="x", pady=3)
        ttk.Label(row2, text="Fallback storage space:").pack(side="left", padx=(6, 2))
        self.insp_space_entry = ttk.Entry(row2, width=52)
        self.insp_space_entry.pack(side="left", padx=4, fill="x", expand=True)
        ttk.Button(row2, text="Browse…", command=self._inspector_pick_space).pack(side="left", padx=4)
        ttk.Label(row2, text="(used when the document isn't in SQL, or SQL data is incomplete)"
                  ).pack(side="left", padx=4)

        # Candidate matches (shown when the search hits more than one document).
        cand_frame = ttk.LabelFrame(tab, text="Matches")
        cand_frame.pack(fill="x", padx=8, pady=(0, 4))
        self.insp_candidates = ttk.Treeview(
            cand_frame, columns=("uuid", "title", "filename", "where"),
            show="headings", height=3)
        for col, width in (("uuid", 220), ("title", 380), ("filename", 220), ("where", 90)):
            self.insp_candidates.heading(col, text=col.capitalize())
            self.insp_candidates.column(col, width=width, stretch=(col == "title"))
        self.insp_candidates.pack(fill="x", padx=4, pady=4)
        self.insp_candidates.bind("<<TreeviewSelect>>", lambda _e: self._inspector_show_selected())

        # Document data, grouped, with per-field provenance.
        body = ttk.Frame(tab)
        body.pack(fill="both", expand=True, padx=8, pady=2)
        self.insp_tree = ttk.Treeview(body, columns=("source", "value"), show="tree headings")
        self.insp_tree.heading("#0", text="Field")
        self.insp_tree.column("#0", width=260, stretch=False)
        self.insp_tree.heading("source", text="Source")
        self.insp_tree.column("source", width=110, stretch=False)
        self.insp_tree.heading("value", text="Value")
        self.insp_tree.column("value", width=620, stretch=True)
        insp_vsb = ttk.Scrollbar(body, orient="vertical", command=self.insp_tree.yview)
        self.insp_tree.configure(yscrollcommand=insp_vsb.set)
        insp_vsb.pack(side="right", fill="y")
        self.insp_tree.pack(side="left", fill="both", expand=True)
        self.insp_tree.bind("<<TreeviewSelect>>", lambda _e: self._inspector_show_value())

        # Full value of the selected field (long JSON/text stays readable).
        value_frame = ttk.LabelFrame(tab, text="Selected field - full value")
        value_frame.pack(fill="x", padx=8, pady=4)
        self.insp_value_text = tk.Text(value_frame, height=5, wrap="word")
        self.insp_value_text.pack(fill="x", padx=4, pady=4)

        # PDF bar.
        pdf_frame = ttk.Frame(tab)
        pdf_frame.pack(fill="x", padx=8, pady=(0, 8))
        ttk.Label(pdf_frame, text="PDF:").pack(side="left", padx=(2, 4))
        self.insp_pdf_var = tk.StringVar(value="—")
        ttk.Label(pdf_frame, textvariable=self.insp_pdf_var, foreground="#555"
                  ).pack(side="left", padx=4, fill="x", expand=True)
        self.insp_open_pdf_btn = ttk.Button(pdf_frame, text="Open PDF", state="disabled",
                                            command=self._inspector_open_pdf)
        self.insp_open_pdf_btn.pack(side="right", padx=4)
        self.insp_locate_pdf_btn = ttk.Button(pdf_frame, text="Locate PDF in folder…",
                                              state="disabled",
                                              command=self._inspector_locate_pdf)
        self.insp_locate_pdf_btn.pack(side="right", padx=4)

        # Current lookup state: candidates + assembled view + full values + pdf.
        self._insp_state = {"candidates": [], "values": {}, "pdf": None, "filename": ""}

    def _inspector_pick_space(self):
        folder = filedialog.askdirectory(title="Select the storage space folder for this document")
        if not folder:
            return
        if not is_storage_space(folder):
            messagebox.showerror("Document Inspector",
                                 "That folder has no Processed_file_registry.xlsx - "
                                 "it is not a storage space.")
            return
        self.insp_space_entry.delete(0, tk.END)
        self.insp_space_entry.insert(0, folder)

    def _inspector_search(self):
        mode = self.insp_mode_var.get()
        term = self.insp_search_entry.get().strip()
        if not term:
            messagebox.showerror("Document Inspector", "Enter a UUID, title or filename to search for.")
            return

        # Always start with the SQL database.
        matches = [("sql", row) for row in lookup_sql_documents(self.store, mode, term)]

        # Not synced to SQL -> ask for a storage space and search its registry.
        if not matches:
            space = self.insp_space_entry.get().strip()
            if not space:
                if messagebox.askyesno(
                        "Document Inspector",
                        f"No document matching this {mode.lower()} exists in the SQL "
                        "database.\n\nChoose a storage space to search its "
                        "processed-file registry instead?"):
                    self._inspector_pick_space()
                    space = self.insp_space_entry.get().strip()
            if space:
                if not is_storage_space(space):
                    messagebox.showerror("Document Inspector",
                                         "The fallback folder is not a storage space "
                                         "(no Processed_file_registry.xlsx).")
                    return
                matches = [("registry", row)
                           for row in find_registry_documents(space, mode, term)]

        self._insp_state["candidates"] = matches
        self.insp_candidates.delete(*self.insp_candidates.get_children())
        if not matches:
            self._inspector_clear_detail()
            messagebox.showinfo("Document Inspector",
                                f"No document matching this {mode.lower()} was found in the "
                                "SQL database or the chosen storage space.")
            return

        for i, (where, row) in enumerate(matches):
            uuid = row.get("uuid") or row.get("UUID") or ""
            self.insp_candidates.insert(
                "", "end", iid=str(i),
                values=(uuid, str(row.get("title") or ""), str(row.get("filename") or ""),
                        "SQL" if where == "sql" else "Registry"))
        self.insp_candidates.selection_set("0")  # triggers _inspector_show_selected

    def _inspector_show_selected(self):
        sel = self.insp_candidates.selection()
        if not sel:
            return
        try:
            where, row = self._insp_state["candidates"][int(sel[0])]
        except (IndexError, ValueError):
            return

        space = self.insp_space_entry.get().strip()
        sql_row = row if where == "sql" else None
        registry_row = row if where == "registry" else None
        uuid = str(row.get("uuid") or row.get("UUID") or "").strip()

        space_used = None
        if sql_row:
            source = str(sql_row.get("source_folder") or "").strip()
            if is_storage_space(source):
                space_used = source
            elif is_storage_space(space):
                space_used = space
            else:
                # Recorded source_folder is unreachable -> notify user & ask to choose manually
                rec_display = source if source else "(None recorded in SQL database)"
                if messagebox.askyesno(
                    "Storage Space Not Identified",
                    f"The storage space recorded in the SQL database could not be found:\n{rec_display}\n\n"
                    "Would you like to manually choose the storage space folder to resolve this document's files?",
                    parent=self.container,
                ):
                    chosen = filedialog.askdirectory(title="Select Storage Space Folder", parent=self.container)
                    if chosen:
                        # Check if the chosen folder resolves the document's files
                        test_payloads = load_space_payloads(chosen, uuid)
                        if is_storage_space(chosen) or any(test_payloads.values()):
                            space_used = chosen
                            self.insp_space_entry.delete(0, tk.END)
                            self.insp_space_entry.insert(0, chosen)
                            sql_row["source_folder"] = chosen
                            self.store.update_document(uuid, {"source_folder": chosen})
                        else:
                            missing_list = [
                                f"• Analyzed_Data_Files/Abstract_Data_Files/{uuid}_Abstract.json",
                                f"• Analyzed_Data_Files/Introduction_Data_Files/{uuid}_Intro.json",
                                f"• Analyzed_Data_Files/Results_Conclusion_Data_Files/{uuid}_Results_Conclusion.json",
                            ]
                            if not os.path.isfile(os.path.join(chosen, "Processed_file_registry.xlsx")):
                                missing_list.insert(0, "• Processed_file_registry.xlsx")
                            messagebox.showerror(
                                "Resolution Failed — Missing Files",
                                f"The chosen folder:\n{chosen}\n\ndoes not contain the expected files for UUID '{uuid}':\n\n"
                                + "\n".join(missing_list),
                                parent=self.container,
                            )
        elif is_storage_space(space):
            space_used = space

        payloads = load_space_payloads(space_used, uuid) if space_used else {}
        view = assemble_document_view(sql_row=sql_row, registry_row=registry_row, payloads=payloads)
        self._inspector_fill_tree(view)

        pdf = find_pdf(sql_row=sql_row, registry_row=registry_row, space_folder=space_used, payloads=payloads)
        filename = document_filename(sql_row, registry_row)
        self._insp_state.update(pdf=pdf, filename=filename, current_row=sql_row or registry_row)
        if pdf:
            self.insp_pdf_var.set(pdf)
        elif filename:
            self.insp_pdf_var.set(f"'{filename}' not found at recorded path — click 'Open PDF' or 'Locate PDF' to resolve.")
        else:
            self.insp_pdf_var.set("No filename recorded for this document.")
        self.insp_open_pdf_btn.configure(state="normal" if (pdf or sql_row) else "disabled")
        self.insp_locate_pdf_btn.configure(state="normal" if filename else "disabled")

    def _inspector_open_pdf(self):
        pdf = self._insp_state.get("pdf")
        if pdf and os.path.isfile(pdf):
            open_path(pdf)
            return
        row = self._insp_state.get("current_row")
        if row:
            resolved = resolve_doc_target_path(row, "pdf", store=self.store, parent=self.container)
            if resolved:
                self._insp_state["pdf"] = resolved
                self.insp_pdf_var.set(resolved)
                open_path(resolved)

    def _inspector_fill_tree(self, view_rows):
        self.insp_tree.delete(*self.insp_tree.get_children())
        self._insp_state["values"] = {}
        self.insp_value_text.delete("1.0", tk.END)
        groups = {}
        for group, field, value, source in view_rows:
            if group not in groups:
                groups[group] = self.insp_tree.insert("", "end", text=group, open=True)
            preview = value if len(value) <= 200 else value[:200] + " …"
            iid = self.insp_tree.insert(groups[group], "end", text=field,
                                        values=(source, preview.replace("\n", " ")))
            self._insp_state["values"][iid] = value

    def _inspector_show_value(self):
        sel = self.insp_tree.selection()
        if not sel:
            return
        value = self._insp_state["values"].get(sel[0])
        if value is None:
            return
        self.insp_value_text.delete("1.0", tk.END)
        self.insp_value_text.insert("1.0", value)

    def _inspector_clear_detail(self):
        self.insp_tree.delete(*self.insp_tree.get_children())
        self.insp_value_text.delete("1.0", tk.END)
        self._insp_state.update(values={}, pdf=None, filename="")
        self.insp_pdf_var.set("—")
        self.insp_open_pdf_btn.configure(state="disabled")
        self.insp_locate_pdf_btn.configure(state="disabled")

    def _inspector_open_pdf(self):
        pdf = self._insp_state.get("pdf")
        if pdf and os.path.isfile(pdf):
            open_path(pdf)
        else:
            messagebox.showerror("Document Inspector", "The PDF file is no longer at the recorded path.")

    def _inspector_locate_pdf(self):
        filename = self._insp_state.get("filename")
        if not filename:
            return
        root = filedialog.askdirectory(
            title=f"Choose the folder to search (recursively) for '{filename}'")
        if not root:
            return

        holder = {"matches": []}

        def work(progress, should_cancel):
            progress(text=f"Searching for '{filename}' under {root}…")
            holder["matches"] = search_pdf_recursive(
                root, filename, should_cancel=should_cancel,
                progress_callback=lambda scanned, d: progress(
                    text=f"Scanned {scanned} folder(s)… {os.path.basename(d)}"))
            return len(holder["matches"])

        def on_success(_n):
            matches = holder["matches"]
            if not matches:
                self.insp_pdf_var.set(f"'{filename}' was not found anywhere under {root}.")
                return
            chosen = matches[0] if len(matches) == 1 else self._inspector_pick_match(matches)
            if not chosen:
                return
            self._insp_state["pdf"] = chosen
            self.insp_pdf_var.set(chosen)
            self.insp_open_pdf_btn.configure(state="normal")

        self._run_threaded(work, "PDF search", result_word="found", on_success=on_success)

    def _inspector_pick_match(self, matches):
        """Modal chooser when the recursive search finds several copies."""
        dialog = tk.Toplevel(self.container)
        dialog.title("Multiple PDFs found - pick one")
        dialog.transient(self.container)
        dialog.grab_set()
        ttk.Label(dialog, text="The filename exists in more than one place:").pack(padx=10, pady=6)
        box = tk.Listbox(dialog, width=100, height=min(len(matches), 12))
        for m in matches:
            box.insert(tk.END, m)
        box.selection_set(0)
        box.pack(fill="both", expand=True, padx=10, pady=4)
        chosen = {}

        def use_selected():
            sel = box.curselection()
            if sel:
                chosen["path"] = matches[sel[0]]
            dialog.destroy()

        ttk.Button(dialog, text="Use selected", command=use_selected).pack(pady=8)
        self.container.wait_window(dialog)
        return chosen.get("path")

    # ============================================================== Database
    def _build_database_tab(self, nb):
        tab = make_scrollable_tab(nb, "Database")
        
        # State for Database Tab
        self.db_visible_columns = list(DEFAULT_OVERVIEW_FIELDS)
        if "uuid" not in self.db_visible_columns:
            self.db_visible_columns.insert(0, "uuid")
        self.db_filters = {}

        # -- cross-space stats panel
        stats_frame = ttk.LabelFrame(tab, text="Database statistics")
        stats_frame.pack(fill="x", padx=8, pady=(8, 4))
        self.stats_label = ttk.Label(stats_frame, text="", justify="left", anchor="w")
        self.stats_label.pack(side="left", fill="x", expand=True, padx=8, pady=6)
        ttk.Button(stats_frame, text="Refresh", command=self._refresh_database_tab).pack(side="right", padx=8)

        # -- raw table browser
        browse_frame = ttk.LabelFrame(tab, text="All documents")
        browse_frame.pack(fill="both", expand=True, padx=8, pady=4)
        top = ttk.Frame(browse_frame)
        top.pack(fill="x", padx=4, pady=4)
        
        ttk.Label(top, text="Search (Title/File/UUID):").pack(side="left")
        self.db_search = tk.StringVar()
        e = ttk.Entry(top, textvariable=self.db_search, width=20)
        e.pack(side="left", padx=4)
        e.bind("<Return>", lambda ev: self._load_db_table())
        ttk.Button(top, text="Search", command=self._load_db_table).pack(side="left", padx=2)
        
        ttk.Button(top, text="Advanced Filters...", command=self._open_db_filters).pack(side="left", padx=8)
        ttk.Button(top, text="Select Columns...", command=self._open_db_column_selector).pack(side="left", padx=2)
        ttk.Button(top, text="Delete Column(s)...", command=self._open_db_delete_columns).pack(side="left", padx=8)
        ttk.Button(top, text="Export visible columns...",
                   command=self._export_db_columns_quick).pack(side="left", padx=8)
        
        self.db_browse_status = ttk.Label(top, text="")
        self.db_browse_status.pack(side="right")

        self.db_tree = ttk.Treeview(browse_frame, show="headings", height=8, selectmode="extended")
        dv = ttk.Scrollbar(browse_frame, orient="vertical", command=self.db_tree.yview)
        dh = ttk.Scrollbar(browse_frame, orient="horizontal", command=self.db_tree.xview)
        self.db_tree.configure(yscrollcommand=dv.set, xscrollcommand=dh.set)
        dv.pack(side="right", fill="y")
        dh.pack(side="bottom", fill="x")
        self.db_tree.pack(side="left", fill="both", expand=True)
        
        # Add Delete Button below tree
        btm = ttk.Frame(browse_frame)
        btm.pack(fill="x", padx=4, pady=4)
        ttk.Button(btm, text="Delete Selected Document(s) & Local Files", command=self._delete_db_selected).pack(side="right")

        # -- ad-hoc SELECT query box
        query_frame = ttk.LabelFrame(tab, text="SQL query (read-only SELECT)")
        query_frame.pack(fill="both", expand=True, padx=8, pady=4)
        self.sql_text = tk.Text(query_frame, height=3, wrap="word")
        self.sql_text.pack(fill="x", padx=4, pady=4)
        self.sql_text.insert("1.0", "SELECT title, publication_year,  classification FROM documents")
        qbar = ttk.Frame(query_frame)
        qbar.pack(fill="x", padx=4)
        ttk.Button(qbar, text="Run query", command=self._run_sql_query).pack(side="left")
        self.sql_status = ttk.Label(qbar, text="Only a single SELECT is allowed.")
        self.sql_status.pack(side="left", padx=8)
        ttk.Button(qbar, text="Export result…", command=self._export_sql_result).pack(side="right")
        self.sql_tree = ttk.Treeview(query_frame, show="headings", height=6)
        sv = ttk.Scrollbar(query_frame, orient="vertical", command=self.sql_tree.yview)
        sh = ttk.Scrollbar(query_frame, orient="horizontal", command=self.sql_tree.xview)
        self.sql_tree.configure(yscrollcommand=sv.set, xscrollcommand=sh.set)
        sv.pack(side="right", fill="y")
        sh.pack(side="bottom", fill="x")
        self.sql_tree.pack(side="left", fill="both", expand=True)
        self._last_sql_result = ([], [])

        self._refresh_database_tab()

    def _treeview_sort_column(self, tv, col, reverse):
        """Sort treeview content when a column header is clicked."""
        l = [(tv.set(k, col), k) for k in tv.get_children('')]
        try:
            l.sort(key=lambda t: float(t[0]), reverse=reverse)
        except ValueError:
            l.sort(reverse=reverse)

        for index, (val, k) in enumerate(l):
            tv.move(k, '', index)

        tv.heading(col, command=lambda: self._treeview_sort_column(tv, col, not reverse))

    @staticmethod
    def _fill_tree_sortable(tree, columns, rows, sort_callback, limit=2000):
        tree.delete(*tree.get_children())
        tree["columns"] = columns
        for c in columns:
            tree.heading(c, text=c, command=lambda _c=c: sort_callback(tree, _c, False))
            tree.column(c, width=max(70, min(240, len(str(c)) * 11)), anchor="w")
        for r in rows[:limit]:
            # Store the UUID as the IID so we can easily delete it later
            iid = r.get("uuid") if "uuid" in r else None
            tree.insert("", "end", iid=iid, values=[r.get(c) for c in columns])

    def _refresh_database_tab(self):
        st = self.store.stats()
        spaces = ", ".join(f"{os.path.basename(p['source_folder'].rstrip('/')) or p['source_folder']}={p['count']}"
                           for p in st["per_space"][:6]) or "none"
        self.stats_label.config(text=(
            f"Total documents: {st['total']}    |    with abstract: {st['with_abstract']}    "
            f"with DOI: {st['with_doi']}    title-classified: {st['with_classification']}    "
            f"abstract-classified: {st.get('with_abstract_classification', 0)}    "
            f"evaluated: {st.get('with_evaluation', 0)}\n"
            f"distinct years: {st['distinct_years']}  \n"
            f"storage spaces: {spaces}"))
        self._load_db_table()

    def _load_db_table(self):
        search = self.db_search.get().strip() or None
        
        # We use the builder method so we can apply dictionary filters
        # If there are no advanced filters, we just do a regular list_documents
        if self.db_filters:
            rows = self.store.build_overview(fields=COLUMNS, filters=self.db_filters)
            # Apply text search manually if advanced filters are used
            if search:
                s_lower = search.lower()
                rows = [r for r in rows if s_lower in str(r.get('title','')).lower() or 
                                            s_lower in str(r.get('filename','')).lower() or 
                                            s_lower in str(r.get('uuid','')).lower()]
        else:
            rows = self.store.list_documents(search)
            
        self._current_db_rows = rows # Save state for quick export
        self._fill_tree_sortable(self.db_tree, self.db_visible_columns, rows, self._treeview_sort_column)
        self.db_browse_status.config(text=f"{len(rows)} row(s)")

    def _open_db_column_selector(self):
        """Dialog to pick which columns are visible in the db_tree."""
        dlg = tk.Toplevel(self.container)
        dlg.title("Select Visible Columns")
        dlg.geometry("620x460")
        dlg.transient(self.container.winfo_toplevel())
        dlg.grab_set()

        ttk.Label(dlg, text="Tick the columns to display in the Database table:",
                  font=("Arial", 10, "bold")).pack(anchor="w", padx=10, pady=(10, 4))

        picker = ttk.Frame(dlg)
        picker.pack(fill="both", expand=True, padx=10)
        canvas = tk.Canvas(picker, highlightthickness=0)
        vsb = ttk.Scrollbar(picker, orient="vertical", command=canvas.yview)
        inner = ttk.Frame(canvas)
        canvas.configure(yscrollcommand=vsb.set)
        vsb.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        canvas.create_window((0, 0), window=inner, anchor="nw")
        inner.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))

        col_vars = {}
        for i, col in enumerate(COLUMNS):
            var = tk.BooleanVar(value=col in DEFAULT_TICKED_SQL_COLUMNS)
            col_vars[col] = var
            # Disable unchecking UUID as we need it for operations
            state = "disabled" if col == "uuid" else "normal"
            ttk.Checkbutton(inner, text=col, variable=var, state=state).grid(
                row=i // 4, column=i % 4, sticky="w", padx=4, pady=1)

        selbar = ttk.Frame(dlg)
        selbar.pack(fill="x", padx=10, pady=(4, 0))
        ttk.Button(selbar, text="Select all",
                   command=lambda: [v.set(True) for v in col_vars.values()]).pack(side="left")
        ttk.Button(selbar, text="Clear all",
                   command=lambda: [v.set(False) for k,v in col_vars.items() if k != 'uuid']).pack(side="left", padx=6)

        def _apply():
            self.db_visible_columns = [c for c in COLUMNS if col_vars[c].get()]
            dlg.destroy()
            self._load_db_table()

        btns = ttk.Frame(dlg)
        btns.pack(fill="x", padx=10, pady=(4, 10))
        ttk.Button(btns, text="Apply", command=_apply).pack(side="left")
        ttk.Button(btns, text="Cancel", command=dlg.destroy).pack(side="left", padx=8)

    def _open_db_filters(self):
        """Dialog to apply specific column filters to the database query."""
        dlg = tk.Toplevel(self.container)
        dlg.title("Advanced Filters")
        dlg.geometry("400x300")
        dlg.transient(self.container.winfo_toplevel())
        dlg.grab_set()

        f_frame = ttk.Frame(dlg)
        f_frame.pack(fill="both", expand=True, padx=10, pady=10)
        
        ttk.Label(f_frame, text="Storage folder:").grid(row=0, column=0, sticky="w", pady=5)
        source_var = tk.StringVar(value=self.db_filters.get("source_folder", ""))
        ttk.Combobox(f_frame, textvariable=source_var, width=30, values=[""] + self.store.list_source_folders()).grid(row=0, column=1, pady=5)
        
        ttk.Label(f_frame, text="Publication Year:").grid(row=1, column=0, sticky="w", pady=5)
        year_var = tk.StringVar(value=self.db_filters.get("publication_year", ""))
        ttk.Entry(f_frame, textvariable=year_var, width=32).grid(row=1, column=1, pady=5)
        
                
        ttk.Label(f_frame, text="Research Area:").grid(row=3, column=0, sticky="w", pady=5)
        ra_var = tk.StringVar(value=self.db_filters.get("research_area", ""))
        ttk.Entry(f_frame, textvariable=ra_var, width=32).grid(row=3, column=1, pady=5)

        ttk.Label(f_frame, text="Classification Topic:").grid(row=4, column=0, sticky="w", pady=5)
        topic_var = tk.StringVar(value=self.db_filters.get("topic", ""))
        ttk.Entry(f_frame, textvariable=topic_var, width=32).grid(row=4, column=1, pady=5)

        def _apply():
            self.db_filters = {}
            if source_var.get().strip(): self.db_filters["source_folder"] = source_var.get().strip()
            if year_var.get().strip(): self.db_filters["publication_year"] = year_var.get().strip()
            if ra_var.get().strip(): self.db_filters["research_area"] = ra_var.get().strip()
            if topic_var.get().strip(): self.db_filters["topic"] = topic_var.get().strip()
            dlg.destroy()
            self._load_db_table()
            
        def _clear():
            self.db_filters = {}
            dlg.destroy()
            self._load_db_table()

        btns = ttk.Frame(dlg)
        btns.pack(fill="x", padx=10, pady=(4, 10))
        ttk.Button(btns, text="Apply Filters", command=_apply).pack(side="left")
        ttk.Button(btns, text="Clear Filters", command=_clear).pack(side="left", padx=8)
        ttk.Button(btns, text="Cancel", command=dlg.destroy).pack(side="right")
        
    def _open_db_delete_columns(self):
        """Dialog to select and drop custom columns from the database."""
        from alr.common.sql_store import _BASE_COLUMNS, COLUMNS

        # Custom columns are any columns currently in the DB that are not part of the frozen base schema
        custom_cols = [c for c in COLUMNS if c not in _BASE_COLUMNS]

        if not custom_cols:
            messagebox.showinfo("Delete Columns", "There are no custom columns in the database to delete.")
            return

        dlg = tk.Toplevel(self.container)
        dlg.title("Delete Custom Columns")
        dlg.geometry("400x400")
        dlg.transient(self.container.winfo_toplevel())
        dlg.grab_set()

        ttk.Label(dlg, text="Select custom columns to permanently delete:",
                  font=("Arial", 10, "bold")).pack(anchor="w", padx=10, pady=(10, 4))
        ttk.Label(dlg, text="Warning: This drops the column and all its data.\nThis cannot be undone.",
                  foreground="red").pack(anchor="w", padx=10, pady=(0, 10))

        picker = ttk.Frame(dlg)
        picker.pack(fill="both", expand=True, padx=10)
        canvas = tk.Canvas(picker, highlightthickness=0)
        vsb = ttk.Scrollbar(picker, orient="vertical", command=canvas.yview)
        inner = ttk.Frame(canvas)
        canvas.configure(yscrollcommand=vsb.set)
        vsb.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        canvas.create_window((0, 0), window=inner, anchor="nw")
        inner.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))

        col_vars = {}
        for i, col in enumerate(custom_cols):
            var = tk.BooleanVar(value=False)
            col_vars[col] = var
            ttk.Checkbutton(inner, text=col, variable=var).grid(
                row=i, column=0, sticky="w", padx=4, pady=2)

        def _do_delete():
            to_delete = [c for c, v in col_vars.items() if v.get()]
            if not to_delete:
                messagebox.showinfo("No Selection", "Select at least one column to delete.", parent=dlg)
                return

            msg = f"Are you sure you want to permanently delete these {len(to_delete)} column(s)?\n\n" + "\n".join(to_delete)
            if not messagebox.askyesno("Confirm Delete", msg, parent=dlg, icon='warning'):
                return

            deleted = 0
            for col in to_delete:
                try:
                    self.store.drop_column(col)
                    deleted += 1
                    if col in self.db_visible_columns:
                        self.db_visible_columns.remove(col)
                    if col in self._field_vars:
                        del self._field_vars[col]
                except Exception as e:
                    messagebox.showerror("Error", f"Failed to drop '{col}': {e}", parent=dlg)

            dlg.destroy()
            if deleted > 0:
                messagebox.showinfo("Success", f"Successfully deleted {deleted} column(s).")
                self._refresh_all()

        btns = ttk.Frame(dlg)
        btns.pack(fill="x", padx=10, pady=(4, 10))
        ttk.Button(btns, text="Delete Selected", command=_do_delete).pack(side="left")
        ttk.Button(btns, text="Cancel", command=dlg.destroy).pack(side="left", padx=8)

    def _delete_db_selected(self):
        """Delete selected rows from SQL and completely wipe local files."""
        selections = self.db_tree.selection()
        if not selections:
            messagebox.showinfo("No Selection", "Select one or more documents to delete.")
            return
            
        if not messagebox.askyesno("Confirm Deep Delete", 
                                   f"Permanently delete {len(selections)} document(s)?\n\nThis will remove them from the SQL database AND attempt to permanently delete all associated PDF and JSON files from their local storage spaces.\n\nThis cannot be undone.", icon='warning'):
            return

        deleted_files = 0
        deleted_sql = 0
        
        for uuid in selections:
            # 1. Fetch document to get source folder and relative path
            doc = self.store.get_document(uuid)
            if not doc: continue
            
            source = doc.get("source_folder")
            
            # 2. Delete Local Files
            if source and os.path.exists(source):
                import shutil
                from alr.common.file_manager import DataAnalyzeManager
                mf = DataAnalyzeManager(source)
                mf.update_id_files(uuid)
                
                files_to_remove = [
                    mf.raw_sec_json_path,
                    mf.raw_chunks_json_path,
                    mf.file_usage_log_path,
                    mf.ref_json_path,
                    mf.abstract_json_path,
                    mf.intro_json_path,
                    mf.rescon_json_path,
                    doc.get("relative_path") # The actual PDF
                ]
                
                for f_path in files_to_remove:
                    if f_path and os.path.exists(f_path):
                        try:
                            os.remove(f_path)
                            deleted_files += 1
                        except Exception:
                            pass
                            
                folders_to_remove = [mf.tables_storage_path, mf.image_storage_path]
                for fld in folders_to_remove:
                    if fld and os.path.exists(fld):
                        try:
                            shutil.rmtree(fld)
                            deleted_files += 1
                        except Exception:
                            pass

            # 3. Delete from SQL DB
            self.store.delete_document(uuid)
            deleted_sql += 1

        self._refresh_database_tab()
        messagebox.showinfo("Deleted", f"Successfully removed {deleted_sql} document(s) from SQL and deleted {deleted_files} associated local file(s)/folder(s).")

    def _export_db_columns_quick(self):
        """Export currently filtered rows using currently visible columns."""
        if not hasattr(self, '_current_db_rows') or not self._current_db_rows:
            messagebox.showinfo("Nothing to export", "No documents match the current filters.")
            return
            
        rows = [{c: r.get(c) for c in self.db_visible_columns} for r in self._current_db_rows]
        self._export_rows(self.db_visible_columns, rows, "filtered_database_export")

    def _run_sql_query(self):
        sql = self.sql_text.get("1.0", tk.END)
        try:
            cols, rows = self.store.run_select(sql)
            self._fill_tree_sortable(self.sql_tree, cols, rows, self._treeview_sort_column)
            self._last_sql_result = (cols, rows)
            self.sql_status.config(text=f"{len(rows)} row(s).")
        except Exception as e:
            self.sql_status.config(text=str(e))
            messagebox.showerror("Query error", str(e))

    def _export_sql_result(self):
        cols, rows = self._last_sql_result
        if not rows:
            messagebox.showinfo("Nothing to export", "Run a query that returns rows first.")
            return
        self._export_rows(cols, rows, "query_result")

    # The old _export_db_columns method can be deleted or kept, but we wired the 
    # button to _export_db_columns_quick since we now have visual column selectors.

    def _export_db_columns(self):
        """Export database documents to Excel by ticking columns — no SQL needed.

        Opens a dialog with one checkbox per database column, an optional
        storage-space filter, and an option to honor the browser's current
        filter text. The data comes straight from the SQLite store
        (``list_documents``), so what you export is what the browser shows.
        """
        dlg = tk.Toplevel(self.container)
        dlg.title("Export columns to Excel")
        dlg.geometry("620x460")
        dlg.transient(self.container.winfo_toplevel())
        dlg.grab_set()

        ttk.Label(dlg, text="Tick the columns to include in the Excel file:",
                  font=("Arial", 10, "bold")).pack(anchor="w", padx=10, pady=(10, 4))

        # Scrollable checkbox grid (same pattern as the Overviews field picker).
        picker = ttk.Frame(dlg)
        picker.pack(fill="both", expand=True, padx=10)
        canvas = tk.Canvas(picker, highlightthickness=0)
        vsb = ttk.Scrollbar(picker, orient="vertical", command=canvas.yview)
        inner = ttk.Frame(canvas)
        canvas.configure(yscrollcommand=vsb.set)
        vsb.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        canvas.create_window((0, 0), window=inner, anchor="nw")
        inner.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))

        col_vars = {}
        for i, col in enumerate(COLUMNS):
            var = tk.BooleanVar(value=col in DEFAULT_TICKED_SQL_COLUMNS)
            col_vars[col] = var
            ttk.Checkbutton(inner, text=col, variable=var).grid(
                row=i // 4, column=i % 4, sticky="w", padx=4, pady=1)

        selbar = ttk.Frame(dlg)
        selbar.pack(fill="x", padx=10, pady=(4, 0))
        ttk.Button(selbar, text="Select all",
                   command=lambda: [v.set(True) for v in col_vars.values()]).pack(side="left")
        ttk.Button(selbar, text="Clear all",
                   command=lambda: [v.set(False) for v in col_vars.values()]).pack(side="left", padx=6)

        opts = ttk.Frame(dlg)
        opts.pack(fill="x", padx=10, pady=6)
        ttk.Label(opts, text="Storage space (optional):").grid(row=0, column=0, sticky="w")
        space_var = tk.StringVar(value="")
        ttk.Combobox(opts, textvariable=space_var, width=48,
                     values=[""] + self.store.list_source_folders()).grid(
            row=0, column=1, sticky="w", padx=6, pady=2)
        current_search = self.db_search.get().strip()
        use_filter = tk.BooleanVar(value=bool(current_search))
        chk = ttk.Checkbutton(
            opts, variable=use_filter,
            text=f"Apply the browser's filter text ({current_search!r})" if current_search
                 else "Apply the browser's filter text (empty — no effect)")
        chk.grid(row=1, column=0, columnspan=2, sticky="w", pady=2)

        def _do_export():
            cols = [c for c in COLUMNS if col_vars[c].get()]
            if not cols:
                messagebox.showinfo("No columns", "Tick at least one column to export.",
                                    parent=dlg)
                return
            search = current_search if (use_filter.get() and current_search) else None
            rows = self.store.list_documents(search)
            space = space_var.get().strip()
            if space:
                rows = [r for r in rows if (r.get("source_folder") or "") == space]
            if not rows:
                messagebox.showinfo("Nothing to export",
                                    "No documents match the chosen filters.", parent=dlg)
                return
            rows = [{c: r.get(c) for c in cols} for r in rows]
            dlg.destroy()
            self._export_rows(cols, rows, "database_export")

        btns = ttk.Frame(dlg)
        btns.pack(fill="x", padx=10, pady=(4, 10))
        ttk.Button(btns, text="Export…", command=_do_export).pack(side="left")
        ttk.Button(btns, text="Cancel", command=dlg.destroy).pack(side="left", padx=8)

    # ============================================================= Overviews
    def _build_overviews_tab(self, nb):
        tab = make_scrollable_tab(nb, "Overviews")

        # Field picker (scrollable checkboxes)
        picker = ttk.LabelFrame(tab, text="Columns to include")
        picker.pack(fill="x", padx=8, pady=6)
        canvas = tk.Canvas(picker, height=90, highlightthickness=0)
        inner = ttk.Frame(canvas)
        hsb = ttk.Scrollbar(picker, orient="horizontal", command=canvas.xview)
        canvas.configure(xscrollcommand=hsb.set)
        canvas.pack(side="top", fill="x", expand=True)
        hsb.pack(side="bottom", fill="x")
        canvas.create_window((0, 0), window=inner, anchor="nw")
        inner.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        for i, col in enumerate(COLUMNS):
            var = tk.BooleanVar(value=col in DEFAULT_OVERVIEW_FIELDS)
            self._field_vars[col] = var
            ttk.Checkbutton(inner, text=col, variable=var).grid(
                row=i // 6, column=i % 6, sticky="w", padx=4, pady=1)

        # Filters
        filt = ttk.LabelFrame(tab, text="Filters (optional)")
        filt.pack(fill="x", padx=8, pady=4)
        ttk.Label(filt, text="Storage folder:").grid(row=0, column=0, sticky="w", padx=4, pady=3)
        self.filter_source = ttk.Combobox(filt, width=44, values=[""] + self.store.list_source_folders())
        self.filter_source.grid(row=0, column=1, padx=4, pady=3)
        ttk.Label(filt, text="Year:").grid(row=0, column=2, sticky="w", padx=4)
        self.filter_year = ttk.Entry(filt, width=8); self.filter_year.grid(row=0, column=3, padx=4)
        ttk.Label(filt, text="Research area:").grid(row=1, column=0, sticky="w", padx=4, pady=3)
        self.filter_ra = ttk.Entry(filt, width=20); self.filter_ra.grid(row=1, column=1, sticky="w", padx=4)
        ttk.Label(filt, text="Classification topic:").grid(row=1, column=2, sticky="w", padx=4)
        self.filter_topic = ttk.Entry(filt, width=24); self.filter_topic.grid(row=1, column=3, sticky="w", padx=4)
        ttk.Label(filt, text="(matches title or abstract tags)").grid(row=2, column=0, columnspan=4, sticky="w", padx=4, pady=(0,3))

        # Grouping + chart + templates + natural language
        adv = ttk.LabelFrame(tab, text="Grouping, templates & natural language")
        adv.pack(fill="x", padx=8, pady=4)
        ttk.Label(adv, text="Group by:").grid(row=0, column=0, sticky="w", padx=4, pady=3)
        self.group_by_var = tk.StringVar(value="(none)")
        ttk.Combobox(adv, textvariable=self.group_by_var, width=22, state="readonly",
                     values=["(none)"] + list(COLUMNS)).grid(row=0, column=1, padx=4, pady=3, sticky="w")
        ttk.Label(adv, text="Chart:").grid(row=0, column=2, sticky="w", padx=4)
        self.chart_type_var = tk.StringVar(value="bar")
        ttk.Combobox(adv, textvariable=self.chart_type_var, width=8, state="readonly",
                     values=["bar", "pie"]).grid(row=0, column=3, padx=4, sticky="w")

        ttk.Label(adv, text="Template:").grid(row=1, column=0, sticky="w", padx=4, pady=3)
        self.template_var = tk.StringVar()
        self.template_combo = ttk.Combobox(adv, textvariable=self.template_var, width=22, state="readonly")
        self.template_combo.grid(row=1, column=1, padx=4, pady=3, sticky="w")
        ttk.Button(adv, text="Load", command=self._load_template).grid(row=1, column=2, padx=2)
        ttk.Button(adv, text="Save…", command=self._save_template).grid(row=1, column=3, padx=2)
        ttk.Button(adv, text="Delete", command=self._delete_template).grid(row=1, column=4, padx=2)

        ttk.Label(adv, text="Describe:").grid(row=2, column=0, sticky="w", padx=4, pady=3)
        self.nl_entry = ttk.Entry(adv, width=60)
        self.nl_entry.grid(row=2, column=1, columnspan=3, padx=4, pady=3, sticky="w")
        ttk.Button(adv, text="Build from description", command=self._build_from_description).grid(row=2, column=4, padx=2)

        # Per-topic counts (splits the comma-joined classification tags).
        topic_row = ttk.Frame(adv)
        topic_row.grid(row=3, column=0, columnspan=5, sticky="w", padx=4, pady=(2, 3))
        ttk.Label(topic_row, text="Topic counts from:").pack(side="left")
        self.topic_col_var = tk.StringVar(value="Title classification")
        ttk.Combobox(topic_row, textvariable=self.topic_col_var, width=22, state="readonly",
                     values=["Title classification", "Abstract classification"]).pack(side="left", padx=4)
        ttk.Button(topic_row, text="Show topic counts", command=self._show_topic_counts).pack(side="left", padx=4)
        ttk.Label(topic_row, text="(one row/bar per topic; honours filters above)").pack(side="left", padx=4)

        btns = ttk.Frame(tab)
        btns.pack(fill="x", padx=8, pady=4)
        ttk.Button(btns, text="Preview", command=self._preview_overview).pack(side="left", padx=3)
        ttk.Button(btns, text="Show chart", command=self._show_chart).pack(side="left", padx=3)
        ttk.Button(btns, text="Export Excel", command=lambda: self._export_overview("xlsx")).pack(side="left", padx=3)
        ttk.Button(btns, text="Export CSV", command=lambda: self._export_overview("csv")).pack(side="left", padx=3)
        ttk.Button(btns, text="Export chart…", command=self._export_chart).pack(side="left", padx=3)
        self.overview_status = ttk.Label(btns, text="")
        self.overview_status.pack(side="right", padx=6)

        # Preview table (left) + chart (right)
        split = ttk.PanedWindow(tab, orient="horizontal")
        split.pack(fill="both", expand=True, padx=8, pady=4)
        prev = ttk.Frame(split)
        split.add(prev, weight=3)
        self.overview_tree = ttk.Treeview(prev, show="headings")
        ovsb = ttk.Scrollbar(prev, orient="vertical", command=self.overview_tree.yview)
        ovhsb = ttk.Scrollbar(prev, orient="horizontal", command=self.overview_tree.xview)
        self.overview_tree.configure(yscrollcommand=ovsb.set, xscrollcommand=ovhsb.set)
        ovsb.pack(side="right", fill="y")
        ovhsb.pack(side="bottom", fill="x")
        self.overview_tree.pack(side="left", fill="both", expand=True)
        self.chart_frame = ttk.Frame(split)
        split.add(self.chart_frame, weight=2)

        self._reload_templates()

    def _selected_fields(self):
        return [c for c in COLUMNS if self._field_vars[c].get()] or ["uuid"]

    def _current_filters(self):
        f = {}
        if self.filter_source.get().strip():
            f["source_folder"] = self.filter_source.get().strip()
        if self.filter_year.get().strip():
            f["publication_year"] = self.filter_year.get().strip()
        if self.filter_ra.get().strip():
            f["research_area"] = self.filter_ra.get().strip()
        if self.filter_topic.get().strip():
            f["topic"] = self.filter_topic.get().strip()
        return f

    def _group_by(self):
        g = self.group_by_var.get()
        return g if g and g != "(none)" else None

    def _overview_data(self):
        """Return (columns, rows) for the current overview (grouped or flat)."""
        group_by = self._group_by()
        if group_by:
            rows = self.store.grouped_overview(group_by, self._current_filters())
            return [group_by, "count"], rows
        fields = self._selected_fields()
        return fields, self.store.build_overview(fields, self._current_filters())

    def _preview_overview(self):
        cols, rows = self._overview_data()
        self._fill_tree(self.overview_tree, cols, rows, limit=2000)
        self._last_overview = (cols, rows)
        self._preview_is_topic_counts = False
        self.overview_status.config(text=f"{len(rows)} row(s)" + (" (showing first 2000)" if len(rows) > 2000 else ""))
        if self._group_by():
            self._show_chart()

    def _export_overview(self, kind):
        # When the preview currently shows topic counts, export exactly that --
        # otherwise recomputing the flat/grouped overview would silently export
        # a different table than the one on screen.
        if getattr(self, "_preview_is_topic_counts", False) and getattr(self, "_last_overview", None):
            cols, rows = self._last_overview
            default_name = "topic_counts"
        else:
            cols, rows = self._overview_data()
            default_name = "overview"
        if not rows:
            messagebox.showinfo("Nothing to export", "The overview is empty.")
            return
        self._export_rows(cols, rows, default_name, kind)

    def _export_rows(self, cols, rows, default_name, kind="xlsx"):
        os.makedirs(ALR_overviews_folder, exist_ok=True)
        ext = ".xlsx" if kind == "xlsx" else ".csv"
        path = filedialog.asksaveasfilename(
            title="Export", defaultextension=ext, initialdir=str(ALR_overviews_folder),
            initialfile=f"{default_name}{ext}",
            filetypes=[("Excel files", "*.xlsx")] if kind == "xlsx" else [("CSV files", "*.csv")])
        if not path:
            return
        try:
            if kind == "xlsx" or path.lower().endswith(".xlsx"):
                import pandas as pd
                pd.DataFrame(rows, columns=cols).to_excel(path, index=False)
            else:
                with open(path, "w", newline="", encoding="utf-8") as f:
                    w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
                    w.writeheader()
                    w.writerows(rows)
            messagebox.showinfo("Exported", f"Exported {len(rows)} row(s) to:\n{path}")
        except Exception as e:
            messagebox.showerror("Export failed", str(e))

    # -- charts -------------------------------------------------------------
    def _render_chart(self, labels, values, title):
        """Draw a bar/pie chart of ``labels``/``values`` into the chart frame."""
        try:
            from matplotlib.figure import Figure
            from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
        except Exception as e:
            messagebox.showerror("Chart", f"matplotlib is required for charts: {e}")
            return
        for w in self.chart_frame.winfo_children():
            w.destroy()
        fig = Figure(figsize=(4.0, 3.2), dpi=100)
        ax = fig.add_subplot(111)
        if self.chart_type_var.get() == "pie":
            ax.pie(values, labels=labels, autopct="%1.0f%%", textprops={"fontsize": 7})
        else:
            ax.bar(range(len(values)), values, color="#378ADD")
            ax.set_xticks(range(len(labels)))
            ax.set_xticklabels(labels, rotation=40, ha="right", fontsize=7)
            ax.set_ylabel("count", fontsize=8)
        ax.set_title(title, fontsize=9)
        fig.tight_layout()
        canvas = FigureCanvasTkAgg(fig, master=self.chart_frame)
        canvas.draw()
        canvas.get_tk_widget().pack(fill="both", expand=True)
        self._chart_fig = fig

    def _show_chart(self):
        group_by = self._group_by()
        if not group_by:
            messagebox.showinfo("Chart", "Choose a 'Group by' column to chart an overview.")
            return
        data = self.store.grouped_overview(group_by, self._current_filters())
        if not data:
            messagebox.showinfo("Chart", "No data to chart.")
            return
        data = data[:20]  # keep charts readable
        labels = [str(r[group_by]) for r in data]
        values = [r["count"] for r in data]
        self._render_chart(labels, values, f"documents by {group_by}")

    def _show_topic_counts(self):
        """Per-topic overview: split the classification tags and count per topic."""
        column = "classification" if self.topic_col_var.get().startswith("Title") else "abstract_classification"
        data = self.store.topic_counts(column, self._current_filters())
        cols = ["topic", "count"]
        self._fill_tree(self.overview_tree, cols, data, limit=2000)
        self._last_overview = (cols, data)
        self._preview_is_topic_counts = True
        label = "title" if column == "classification" else "abstract"
        self.overview_status.config(text=f"{len(data)} topic(s) from {label} classification")
        if not data:
            messagebox.showinfo("Topic counts", "No classification tags found. Run classification first.")
            return
        top = data[:20]
        self._render_chart([r["topic"] for r in top], [r["count"] for r in top],
                           f"documents per {label} topic")

    def _export_chart(self):
        if not getattr(self, "_chart_fig", None):
            messagebox.showinfo("Export chart", "Show a chart first.")
            return
        os.makedirs(ALR_overviews_folder, exist_ok=True)
        path = filedialog.asksaveasfilename(
            title="Export chart", defaultextension=".png", initialdir=str(ALR_overviews_folder),
            initialfile="overview_chart.png", filetypes=[("PNG image", "*.png")])
        if not path:
            return
        try:
            self._chart_fig.savefig(path, dpi=150, bbox_inches="tight")
            messagebox.showinfo("Exported", f"Chart saved to:\n{path}")
        except Exception as e:
            messagebox.showerror("Export chart", str(e))

    # -- templates ----------------------------------------------------------
    def _current_spec(self):
        return {
            "fields": self._selected_fields(),
            "filters": self._current_filters(),
            "group_by": self._group_by(),
            "chart": self.chart_type_var.get(),
        }

    def _apply_spec(self, spec):
        fields = set(spec.get("fields") or [])
        for col, var in self._field_vars.items():
            var.set(col in fields)
        f = spec.get("filters") or {}
        self.filter_source.set(f.get("source_folder", "") or "")
        for entry, key in ((self.filter_year, "publication_year"),
                           (self.filter_ra, "research_area"),
                           (self.filter_topic, "topic")):
            entry.delete(0, tk.END)
            entry.insert(0, str(f.get(key, "") or ""))
        self.group_by_var.set(spec.get("group_by") or "(none)")
        if spec.get("chart") in ("bar", "pie"):
            self.chart_type_var.set(spec["chart"])

    def _reload_templates(self):
        names = self.store.list_templates()
        self.template_combo["values"] = names
        if names and not self.template_var.get():
            self.template_var.set(names[0])

    def _save_template(self):
        from tkinter import simpledialog
        name = simpledialog.askstring("Save template", "Template name:", parent=self.container)
        if not name:
            return
        self.store.save_template(name, self._current_spec())
        self.template_var.set(name)
        self._reload_templates()
        messagebox.showinfo("Template", f"Saved overview template '{name}'.")

    def _load_template(self):
        name = self.template_var.get()
        if not name:
            return
        spec = self.store.get_template(name)
        if spec:
            self._apply_spec(spec)
            self._preview_overview()

    def _delete_template(self):
        name = self.template_var.get()
        if name and messagebox.askyesno("Delete template", f"Delete template '{name}'?"):
            self.store.delete_template(name)
            self.template_var.set("")
            self._reload_templates()

    # -- natural language ---------------------------------------------------
    def _build_from_description(self):
        text = self.nl_entry.get().strip()
        if not text:
            return
        if not get_stored_api_key("BlaBla Door"):
            messagebox.showwarning("API key required",
                                   "Building an overview from a description uses the LLM and needs a "
                                   "BlaBla Door API key. Set it in the main application (API Keys…) first.")
            return
        try:
            spec = nl_to_overview_spec(text, list(COLUMNS))
        except Exception as e:
            messagebox.showerror("Natural language", f"Could not interpret the request:\n{e}")
            return
        self._apply_spec(spec)
        self._preview_overview()

    # ================================================================== Guide
    # (title, body) blocks rendered into the Guide tab. Kept as data so the
    # help text is easy to extend when features change.
    HELP_SECTIONS = [
        ("Quick start (typical workflow)",
         "1. Storage Spaces tab -> 'Select folder…' and pick the folder that holds your "
         "analysis results (e.g. ~/ALR DATA). Every recognized storage space is listed.\n"
         "2. Select a space -> 'Link to database' (or 'Link ALL') to import it into the "
         "shared SQLite database.\n"
         "3. Optionally enrich: 'Extract DOI/metadata', 'Classify (title + abstract)', "
         "'Evaluate data'.\n"
         "4. Browse/edit in the Documents tab; inspect in the Database tab; build tables "
         "and charts in the Overviews tab and export them."),

        ("Storage Spaces — Select folder…",
         "Recursively scans the chosen folder for analysis storage spaces (folders created "
         "by a previous 'Analyze Literature' run). Status 'complete' means the space has a "
         "processed-file registry AND at least one analyzed abstract; 'partial' means some "
         "markers are missing. It also lists any bibliographic workbooks found "
         "(*_download_log.xlsx, *_DOI_Metadata.xlsx, publications_metadata.xlsx).\n"
         "Example: select 'D:/ALR DATA' -> 3 spaces found (2 complete, 1 partial), "
         "1 download log."),

        ("Storage Spaces — Link to database / Link ALL",
         "Imports a space's registry + analyzed JSON files into the SQLite database so the "
         "Documents/Database/Overviews tabs can see them. It also merges the space's "
         "recorded DOI/publication metadata workbooks and evaluation overviews into the "
         "database (fill-if-empty). Safe to repeat: re-linking updates "
         "rows to the latest data and never wipes enrichment (DOI/classification/evaluation) "
         "already stored.\n"
         "Every analyzed attribute gets its own column: the 7 abstract ones plus the 4 "
         "Introduction and 5 Results & Conclusion attributes, read from each document's "
         "{uuid}_Abstract / _Intro / _Results_Conclusion.json. A database created before "
         "those columns existed gains them on the next link — nothing to rebuild.\n"
         "If a space holds no analysis JSONs of its own (a common/combined DB keeps the "
         "built databases but not the per-document files), set the 'Analysis JSON search "
         "root' above: it is searched recursively for the missing files, once per link, and "
         "remembered — the main tool's 'Enrichment JSON search root' is the same setting. A "
         "JSON present in the space always wins over one found there, and attributes already "
         "stored are kept when no file turns up.\n"
         "Example: select the 'LLM_Safety_Results' row -> 'Link to database' -> "
         "'linked 42 document(s)'."),

        ("Storage Spaces — Extract DOI/metadata",
         "Reads each PDF's first pages, finds a DOI or arXiv id and looks up bibliographic "
         "metadata (Crossref/arXiv): link, year, publisher, authors. Results go to the "
         "space's dated DOI_Metadata workbook and into the database. Files whose DOI data "
         "already exists (in the database or a previous dated file) are skipped and their "
         "data is carried forward — only new PDFs cost network lookups.\n"
         "Example: run it once -> 40/42 found; run it again next week after adding 3 PDFs "
         "-> only the 3 new files are looked up."),

        ("Storage Spaces — Classify (title + abstract)",
         "Runs the publication classifier twice per document — once on the title, once on "
         "the identified abstract text — against the aerospace/safety taxonomy (Systems "
         "Engineering, Safety Engineering, Risk Assessment, Large Language Models, …). "
         "Needs a BlaBla Door API key (set it in the main application). Results are stored "
         "in the 'classification' and 'abstract_classification' columns and in today's "
         "dated classification workbooks inside the space.\n"
         "Example: after classifying, the Overviews tab filter 'Classification topic: "
         "Large Language Models' returns every matching paper."),

        ("Storage Spaces — Evaluate data",
         "Checks, per analyzed section (Objective, Methodology, Results, …), whether the "
         "extracted content is actually grounded in (a subset of) the abstract text, and "
         "stores per-section true/false counts plus an overall percentage score "
         "('evaluation_score') per document.\n"
         "Example: a paper whose extracted sections all match its abstract scores 100.0; "
         "check scores in the Database tab with:  SELECT title, evaluation_score FROM "
         "documents ORDER BY evaluation_score."),

        ("Storage Spaces — Import bibliographic data",
         "Select one of the discovered workbooks and click 'Import bibliographic data'. "
         "Three kinds are recognized: *_download_log.xlsx (fills link / authors / "
         "publication year / first author), *_DOI_Metadata.xlsx and "
         "publications_metadata.xlsx (fill DOI link / publisher / container / year / "
         "authors / first author). Rows are matched by UUID when the workbook has one, "
         "else by File_Name — and values are only filled where the document has no value "
         "yet, so nothing already in the database is overwritten.\n"
         "Example: '2025-06-12_DOI_Metadata.xlsx' -> 'Updated 17 document(s)'.\n"
         "Note: 'Link to database' also merges these workbooks (plus the evaluation "
         "overview) automatically when it syncs a space."),

        ("Documents — browse & edit",
         "Left: all documents in the database (Search matches title, filename or UUID — "
         "e.g. type 'safety' and press Enter). Right: the selected document's sections, "
         "editable. List sections (Results, Research Areas, Key Concepts) use ONE ITEM PER "
         "LINE. 'Save Changes' writes edits back to the database. 'Open PDF' / 'Open "
         "Abstract JSON' open the underlying files; 'Delete' removes only the database row "
         "(files on disk stay). 'Sync from storage folder…' imports a space directly, and "
         "'Export CSV/Excel…' saves the currently filtered list.\n"
         "Example: search 'MBSE' -> select a paper -> fix a typo in Objective -> Save "
         "Changes."),

        ("Database — statistics & browser",
         "The statistics panel shows totals (documents, with abstract, with DOI, "
         "title/abstract-classified, evaluated) and per-space counts. The 'All documents' "
         "table shows every column; the Filter box matches title/filename/UUID.\n"
         "Example: after running 'Evaluate data', hit Refresh and watch the 'evaluated' "
         "count rise."),

        ("Database — Export columns to Excel…",
         "Exports database documents to an Excel file without writing any SQL: tick the "
         "columns you want (defaults match the overview builder), optionally restrict to "
         "one storage space or reuse the browser's filter text, then choose where to save. "
         "The data comes straight from the SQLite database, so it always reflects the "
         "latest linked/enriched state.\n"
         "Example: tick title + publication_year + classification + evaluation_score, "
         "pick storage space 'LLM_Safety_Results' -> Export… -> "
         "database_export.xlsx with one row per document."),

        ("Database — SQL query (read-only)",
         "Run a single SELECT over the 'documents' table (writes are blocked). "
         "'Export result…' saves the result table.\n"
         "Examples:\n"
         "  SELECT title, publication_year FROM documents WHERE classification LIKE "
         "'%Large Language Models%'\n"
         "  SELECT publication_year, COUNT(*) AS n FROM documents GROUP BY publication_year "
         "ORDER BY n DESC\n"
         "  SELECT title, evaluation_score FROM documents WHERE evaluation_score <> '' "
         "ORDER BY CAST(evaluation_score AS REAL) DESC"),

        ("Overviews — columns & filters",
         "Tick the columns you want, optionally set filters, then 'Preview'. Filters: "
         "Storage folder (exact space), Year (e.g. 2023), Pub type (e.g. Journal Article), "
         "Research area (substring), Classification topic (matches the title OR abstract "
         "classification tags).\n"
         "Example: columns title + publication_year + classification, filter Year=2024, "
         "topic=Risk Assessment -> Preview -> Export Excel."),

        ("Overviews — Group by & charts",
         "Choose a 'Group by' column to turn the overview into value/count rows, drawn as "
         "a bar or pie chart next to the table. 'Export chart…' saves it as PNG.\n"
         "Example: Group by = publication_year, Chart = bar -> Preview -> a papers-per-year "
         "bar chart appears."),

        ("Overviews — Show topic counts",
         "Classification tags are stored comma-joined per document ('Systems Engineering, "
         "Risk Assessment'), so grouping by the classification column would count whole "
         "combinations. 'Show topic counts' splits the tags and counts each topic once per "
         "document — one row/bar per topic — from either the title or the abstract "
         "classification, honouring the filters above. Export then saves exactly the "
         "topic-count table shown.\n"
         "Example: 'Topic counts from: Abstract classification' -> Show topic counts -> "
         "Large Language Models 12, Safety Engineering 9, …"),

        ("Overviews — templates",
         "'Save…' stores the current column/filter/group-by/chart setup under a name; "
         "'Load' restores it (and previews); 'Delete' removes it.\n"
         "Example: save your monthly report layout as 'per-year LLM overview' and reload "
         "it next month."),

        ("Overviews — Build from description (LLM)",
         "Type a plain-English request and let the LLM pick columns, filters and grouping "
         "(needs a BlaBla Door API key). The result is applied to the controls, so you can "
         "inspect/adjust it before exporting.\n"
         "Examples:\n"
         "  'count of documents per publication year for LLM papers'\n"
         "  'title, year and authors of all Risk Assessment papers from 2023'"),

        ("Data Files — identify, merge, export & sync",
         "Pick a storage space ('Select storage space…', or reuse the one selected in the "
         "Storage Spaces tab) — or 'Select folder (scan for spaces)…' to point at a folder "
         "holding SEVERAL storage spaces: they are recognized exactly like in the Storage "
         "Spaces tab and the data files of all of them are listed together, each file "
         "prefixed with its space name. Every Excel data file is listed separately by "
         "kind: publication classification, DOI metadata, processed registry, failed "
         "registry, abstract/introduction/results-conclusion logs, and evaluation overviews.\n"
         "Tick the files you want and 'Merge selected → folder…'. Files of the SAME type "
         "(e.g. several dated Title_Classification workbooks) are merged into one "
         "per-document table — newest run kept per document, the same shape as the SQL "
         "database — and written as 'merged_<type>.xlsx' into the folder you choose. Pick a "
         "group to preview it, then 'Export group…' to save it anywhere as Excel or CSV.\n"
         "'Check & update SQL…' compares each merged group with the database and, where the "
         "data isn't there yet, offers to add it: DOI and classification data fill their "
         "columns (fill-if-empty), while registry/log/evaluation data is offered as a full "
         "space sync. Nothing already in the database is overwritten.\n"
         "Example: tick two dated DOI_Metadata files + the Title_Classification files -> "
         "Merge -> merged_DOI_Metadata.xlsx and merged_Title_Classification.xlsx -> "
         "Check & update SQL -> 'Applied 15 update(s)'."),

        ("Document Inspector (single-document deep dive)",
         "Pick 'Search by' (UUID, Title or Filename), type the term and press Search. "
         "The lookup ALWAYS starts in the SQL database; every value shown carries its "
         "source. Fields that are empty in SQL are filled automatically from the storage "
         "space the document was synced from (Results & Conclusion content only lives "
         "there), each marked 'Storage space'. If the document was never synced to SQL "
         "you are asked to choose a storage space and its Processed_file_registry.xlsx "
         "is searched instead (rows marked 'Registry'). Multiple matches appear in the "
         "Matches list - click one to inspect it; click any field to read its full value "
         "in the pane below. The PDF is located from its known paths (relative_path, the "
         "space's pdf_files folder); when it isn't there, 'Locate PDF in folder…' asks "
         "for a folder and searches it and ALL nested subfolders for the recorded "
         "filename (with progress + cancel), letting you pick when several copies "
         "exist, then 'Open PDF' opens it."),
    ]

    def _build_section_editor_tab(self, nb):
        """Host the section JSON editor here (moved out of the main tool)."""
        from alr.ui.desktop.section_rewriter_view import JSONRestructurerUI
        tab = make_scrollable_tab(nb, "Section Editor")
        self.section_editor = JSONRestructurerUI(tab)
        
    # ============================================= Vector Snapshot & Query
    def _build_vector_snapshot_tab(self, nb):
        tab = make_scrollable_tab(nb, "Vector Snapshot & Query")

        self._vs_snap_vars = {}
        self._vs_vec_vars = {}
        self._vs_vec_checks = {}
        self._vs_last_results = []
        self._vs_ext_tables = {}       # table_name -> meta (for external .sql/.dump/.db)
        self._vs_ext_resolved_path = ""
        self._vs_ext_is_sqlite = True
        self._vs_current_cols = []
        self._vs_locked_id_col = "uuid"

        # --- Part 1: Build Snapshot + Vector DB Zip ---
        build_lf = ttk.LabelFrame(tab, text="1. Create SQLite Snapshot & Vector DB (.zip)")
        build_lf.pack(fill="x", padx=8, pady=(8, 4))

        # Source mode: Active Review SQLite DB vs External .sql / .dump / .db file
        src_bar = ttk.Frame(build_lf)
        src_bar.pack(fill="x", padx=6, pady=(4, 2))
        ttk.Label(src_bar, text="Data source:").pack(side="left")
        self._vs_src_mode = tk.StringVar(value="review_db")
        ttk.Radiobutton(
            src_bar, text="Active Review Database", value="review_db",
            variable=self._vs_src_mode, command=self._vs_on_source_mode_change,
        ).pack(side="left", padx=(6, 10))
        ttk.Radiobutton(
            src_bar, text="External .sql / .dump / .db file", value="external_file",
            variable=self._vs_src_mode, command=self._vs_on_source_mode_change,
        ).pack(side="left", padx=4)

        # External file + table selector row (shown only in external_file mode)
        self._vs_ext_bar = ttk.Frame(build_lf)
        ttk.Label(self._vs_ext_bar, text="File:").pack(side="left")
        self._vs_ext_path_var = tk.StringVar()
        ttk.Entry(self._vs_ext_bar, textvariable=self._vs_ext_path_var, width=44).pack(
            side="left", fill="x", expand=True, padx=4
        )
        ttk.Button(self._vs_ext_bar, text="Browse…", command=self._vs_browse_external_sql).pack(side="left", padx=2)
        ttk.Label(self._vs_ext_bar, text="Table:").pack(side="left", padx=(8, 2))
        self._vs_ext_table_var = tk.StringVar()
        self._vs_ext_table_cb = ttk.Combobox(
            self._vs_ext_bar, textvariable=self._vs_ext_table_var, width=24, state="readonly"
        )
        self._vs_ext_table_cb.pack(side="left", padx=2)
        self._vs_ext_table_cb.bind("<<ComboboxSelected>>", lambda _e: self._vs_on_external_table_select())

        # Middle split: Storage folders (left) + Snap/Vec column picker (right)
        top_split = ttk.Frame(build_lf)
        top_split.pack(fill="x", padx=6, pady=4)

        self._vs_fld_frame = ttk.LabelFrame(top_split, text="Storage folders (multi-select)")
        self._vs_fld_frame.pack(side="left", fill="both", expand=True, padx=(0, 6))

        fld_list_wrap = ttk.Frame(self._vs_fld_frame)
        fld_list_wrap.pack(fill="both", expand=True, padx=4, pady=4)
        self._vs_folder_list = tk.Listbox(
            fld_list_wrap, selectmode="extended", height=5, exportselection=False
        )
        f_vsb = ttk.Scrollbar(fld_list_wrap, orient="vertical", command=self._vs_folder_list.yview)
        self._vs_folder_list.configure(yscrollcommand=f_vsb.set)
        f_vsb.pack(side="right", fill="y")
        self._vs_folder_list.pack(side="left", fill="both", expand=True)

        f_btns = ttk.Frame(self._vs_fld_frame)
        f_btns.pack(fill="x", padx=4, pady=(0, 4))
        ttk.Button(f_btns, text="Select all",
                   command=lambda: self._vs_folder_list.select_set(0, tk.END)).pack(side="left")
        ttk.Button(f_btns, text="Clear",
                   command=lambda: self._vs_folder_list.selection_clear(0, tk.END)).pack(side="left", padx=4)
        ttk.Button(f_btns, text="Refresh", command=self._vs_refresh_sources).pack(side="right")

        col_frame = ttk.LabelFrame(top_split, text="Columns (Snap = prerequisite for Vec)")
        col_frame.pack(side="left", fill="both", expand=True)

        c_canvas = tk.Canvas(col_frame, height=140, highlightthickness=0)
        c_vsb = ttk.Scrollbar(col_frame, orient="vertical", command=c_canvas.yview)
        self._vs_col_inner = ttk.Frame(c_canvas)
        c_canvas.configure(yscrollcommand=c_vsb.set)
        c_vsb.pack(side="right", fill="y")
        c_canvas.pack(side="left", fill="both", expand=True)
        c_canvas.create_window((0, 0), window=self._vs_col_inner, anchor="nw")
        self._vs_col_inner.bind("<Configure>", lambda e: c_canvas.configure(scrollregion=c_canvas.bbox("all")))

        c_btns = ttk.Frame(build_lf)
        c_btns.pack(fill="x", padx=6, pady=(0, 4))
        ttk.Button(c_btns, text="Snap: All", command=lambda: self._vs_set_all_snap(True)).pack(side="left")
        ttk.Button(c_btns, text="Snap: None", command=lambda: self._vs_set_all_snap(False)).pack(side="left", padx=4)
        ttk.Button(c_btns, text="Vec: None",
                   command=lambda: [v.set(False) for v in self._vs_vec_vars.values()]).pack(side="left", padx=8)
        ttk.Button(c_btns, text="Reset Defaults", command=self._vs_reset_default_columns).pack(side="left", padx=4)

        # Embedding backend selection (method, service, optional model override)
        from alr.rag_builders.vector_db_updater import _current_backend
        cur_method, cur_service = _current_backend()

        emb_bar = ttk.Frame(build_lf)
        emb_bar.pack(fill="x", padx=6, pady=(2, 2))

        ttk.Label(emb_bar, text="Method:").pack(side="left")
        self._vs_method_var = tk.StringVar(value=cur_method)
        method_cb = ttk.Combobox(
            emb_bar, textvariable=self._vs_method_var,
            values=["api", "local"], width=8, state="readonly",
        )
        method_cb.pack(side="left", padx=(4, 10))
        method_cb.bind("<<ComboboxSelected>>", lambda _e: self._vs_on_backend_change())

        ttk.Label(emb_bar, text="Service:").pack(side="left")
        self._vs_service_var = tk.StringVar(value=cur_service)
        self._vs_service_cb = ttk.Combobox(
            emb_bar, textvariable=self._vs_service_var,
            values=["BlaBla", "Chat AI", "DLR Ollama"], width=12, state="readonly",
        )
        self._vs_service_cb.pack(side="left", padx=(4, 10))
        self._vs_service_cb.bind("<<ComboboxSelected>>", lambda _e: self._vs_on_backend_change())

        ttk.Label(emb_bar, text="Model (optional):").pack(side="left")
        self._vs_model_var = tk.StringVar(value="")
        self._vs_model_entry = ttk.Entry(emb_bar, textvariable=self._vs_model_var, width=28)
        self._vs_model_entry.pack(side="left", padx=(4, 6))

        self._vs_model_hint = ttk.Label(emb_bar, text="", foreground="#666")
        self._vs_model_hint.pack(side="left")
        self._vs_on_backend_change()

        # Zip name + build trigger
        zip_bar = ttk.Frame(build_lf)
        zip_bar.pack(fill="x", padx=6, pady=(2, 6))
        ttk.Label(zip_bar, text="Zip name:").pack(side="left")
        self._vs_zip_name_var = tk.StringVar(value="vector_snapshot")
        ttk.Entry(zip_bar, textvariable=self._vs_zip_name_var, width=32).pack(side="left", padx=6)
        ttk.Button(zip_bar, text="Build & Save Zip…", command=self._vs_build_zip).pack(side="left", padx=4)
        self._vs_build_status = ttk.Label(zip_bar, text="", foreground="#555")
        self._vs_build_status.pack(side="left", padx=10)

        # --- Part 2: Query Selected Zip ---
        q_lf = ttk.LabelFrame(tab, text="2. Query Vector Snapshot (.zip)")
        q_lf.pack(fill="both", expand=True, padx=8, pady=(4, 8))

        zrow = ttk.Frame(q_lf)
        zrow.pack(fill="x", padx=6, pady=4)
        ttk.Label(zrow, text="Zip file:").pack(side="left")
        self._vs_zip_path_var = tk.StringVar()
        ttk.Entry(zrow, textvariable=self._vs_zip_path_var, width=58).pack(side="left", fill="x", expand=True, padx=4)
        ttk.Button(zrow, text="Browse…", command=self._vs_browse_zip).pack(side="left", padx=2)

        self._vs_zip_info_lbl = ttk.Label(q_lf, text="Select or build a vector snapshot .zip file.", foreground="#555")
        self._vs_zip_info_lbl.pack(anchor="w", padx=8, pady=(0, 4))

        qrow = ttk.Frame(q_lf)
        qrow.pack(fill="x", padx=6, pady=4)
        ttk.Label(qrow, text="Query:").pack(side="left")
        self._vs_query_var = tk.StringVar()
        q_entry = ttk.Entry(qrow, textvariable=self._vs_query_var)
        q_entry.pack(side="left", fill="x", expand=True, padx=4)
        q_entry.bind("<Return>", lambda _e: self._vs_run_query())
        ttk.Label(qrow, text="Top K:").pack(side="left", padx=(6, 2))
        self._vs_topk_var = tk.IntVar(value=10)
        ttk.Spinbox(qrow, from_=1, to=500, textvariable=self._vs_topk_var, width=6).pack(side="left", padx=2)
        ttk.Button(qrow, text="Run Query", command=self._vs_run_query).pack(side="left", padx=6)

        # Sortable Top-K results table
        res_frame = ttk.Frame(q_lf)
        res_frame.pack(fill="both", expand=True, padx=6, pady=4)
        cols = ("score", "uuid", "title", "column", "content")
        self._vs_res_tree = ttk.Treeview(res_frame, columns=cols, show="headings", height=10)
        widths = {"score": 70, "uuid": 95, "title": 240, "column": 140, "content": 420}
        for c in cols:
            self._vs_res_tree.heading(
                c, text=c.capitalize(),
                command=lambda _c=c: self._treeview_sort_column(self._vs_res_tree, _c, False),
            )
            self._vs_res_tree.column(c, width=widths[c], anchor="w", stretch=(c in ("title", "content")))

        rv = ttk.Scrollbar(res_frame, orient="vertical", command=self._vs_res_tree.yview)
        rh = ttk.Scrollbar(res_frame, orient="horizontal", command=self._vs_res_tree.xview)
        self._vs_res_tree.configure(yscrollcommand=rv.set, xscrollcommand=rh.set)
        rv.pack(side="right", fill="y")
        rh.pack(side="bottom", fill="x")
        self._vs_res_tree.pack(side="left", fill="both", expand=True)

        # Bottom action bar: Export / Open in QueryResultViewer
        act_bar = ttk.Frame(q_lf)
        act_bar.pack(fill="x", padx=6, pady=(2, 6))
        self._vs_res_status = ttk.Label(act_bar, text="")
        self._vs_res_status.pack(side="left")
        ttk.Button(act_bar, text="Open in QueryResultViewer",
                   command=self._vs_open_in_viewer).pack(side="right", padx=4)
        ttk.Button(act_bar, text="Export Excel…",
                   command=lambda: self._vs_export_results("xlsx")).pack(side="right", padx=4)
        ttk.Button(act_bar, text="Export CSV…",
                   command=lambda: self._vs_export_results("csv")).pack(side="right", padx=4)

        self._vs_refresh_sources()
        self._vs_populate_columns(list(COLUMNS), locked_id="uuid", use_review_defaults=True)

    def _vs_populate_columns(self, cols: list[str], locked_id: str | None = "uuid", use_review_defaults: bool = True):
        for w in self._vs_col_inner.winfo_children():
            w.destroy()
        self._vs_snap_vars = {}
        self._vs_vec_vars = {}
        self._vs_vec_checks = {}
        self._vs_current_cols = list(cols)
        self._vs_locked_id_col = locked_id

        default_snap = set(DEFAULT_TICKED_SQL_COLUMNS)
        default_vec = set(DEFAULT_VECTOR_COLUMNS)

        for i, col in enumerate(cols):
            row_idx = i // 2
            col_offset = (i % 2) * 3
            is_id = (col == locked_id)

            if use_review_defaults:
                snap_on = is_id or (col in default_snap)
                vec_on = snap_on and (not is_id) and (col in default_vec)
            else:
                snap_on = True
                vec_on = (not is_id) and (col != "source_folder")

            s_var = tk.BooleanVar(value=snap_on)
            v_var = tk.BooleanVar(value=vec_on)
            self._vs_snap_vars[col] = s_var
            self._vs_vec_vars[col] = v_var

            ttk.Label(self._vs_col_inner, text=col, width=24, anchor="w").grid(
                row=row_idx, column=col_offset, sticky="w", padx=(6, 2), pady=1
            )
            ttk.Checkbutton(
                self._vs_col_inner, text="Snap", variable=s_var,
                command=lambda c=col: self._vs_sync_vec_state(c),
                state="disabled" if is_id else "normal",
            ).grid(row=row_idx, column=col_offset + 1, sticky="w", padx=2)

            vec_chk = ttk.Checkbutton(
                self._vs_col_inner, text="Vec", variable=v_var,
                state="normal" if (snap_on and not is_id) else "disabled",
            )
            vec_chk.grid(row=row_idx, column=col_offset + 2, sticky="w", padx=(2, 10))
            self._vs_vec_checks[col] = vec_chk

    def _vs_reset_default_columns(self):
        use_defaults = (self._vs_src_mode.get() == "review_db")
        self._vs_populate_columns(
            self._vs_current_cols,
            locked_id=self._vs_locked_id_col,
            use_review_defaults=use_defaults,
        )

    def _vs_sync_vec_state(self, col: str):
        """Enable Vec only when Snap is checked; unchecking Snap clears and disables Vec."""
        if col == self._vs_locked_id_col:
            return
        if self._vs_snap_vars[col].get():
            self._vs_vec_checks[col].configure(state="normal")
        else:
            self._vs_vec_vars[col].set(False)
            self._vs_vec_checks[col].configure(state="disabled")

    def _vs_set_all_snap(self, checked: bool):
        """Toggle all non-ID Snap checkboxes and keep every Vec checkbox in sync."""
        for col, var in self._vs_snap_vars.items():
            if col == self._vs_locked_id_col:
                continue
            var.set(checked)
            self._vs_sync_vec_state(col)

    def _vs_on_source_mode_change(self):
        mode = self._vs_src_mode.get()
        if mode == "external_file":
            self._vs_ext_bar.pack(fill="x", padx=6, pady=(2, 4), after=self._vs_ext_bar.master.winfo_children()[0])
            self._vs_fld_frame.pack_forget()
            if self._vs_ext_table_var.get():
                self._vs_on_external_table_select()
        else:
            self._vs_ext_bar.pack_forget()
            top_split = self._vs_fld_frame.master
            self._vs_fld_frame.pack(side="left", fill="both", expand=True, padx=(0, 6), before=top_split.winfo_children()[0])
            self._vs_populate_columns(list(COLUMNS), locked_id="uuid", use_review_defaults=True)

    def _vs_browse_external_sql(self):
        path = filedialog.askopenfilename(
            title="Select a .sql, .dump, or SQLite file",
            filetypes=[
                ("SQL / Dump / SQLite files", "*.sql *.dump *.db *.sqlite *.sqlite3"),
                ("All files", "*.*"),
            ],
        )
        if not path:
            return
        self._vs_ext_path_var.set(path)
        from alr.rag_builders.sql_vector_helper import (
            _is_pg_custom_dump, _resolve_pg_custom_dump, _is_sqlite_file,
            index_sqlite_db, index_sql_dump,
        )

        holder = {}

        def work(progress, should_cancel):
            resolved = path
            if _is_pg_custom_dump(path):
                progress(text="Converting PostgreSQL custom .dump via pg_restore…")
                resolved = _resolve_pg_custom_dump(path, os.path.getmtime(path))
            is_sq = _is_sqlite_file(resolved)
            progress(text="Indexing tables and columns…")
            tables = (
                index_sqlite_db(resolved, os.path.getmtime(resolved))
                if is_sq
                else index_sql_dump(resolved, os.path.getmtime(resolved))
            )
            holder.update(resolved=resolved, is_sqlite=is_sq, tables=tables)
            return len(tables)

        def on_success(_n):
            tables = holder.get("tables") or {}
            if not tables:
                messagebox.showwarning("No tables", "No tables were found in the selected file.")
                return
            self._vs_ext_resolved_path = holder["resolved"]
            self._vs_ext_is_sqlite = holder["is_sqlite"]
            self._vs_ext_tables = tables
            names = sorted(tables.keys())
            self._vs_ext_table_cb["values"] = names
            default_tbl = "documents" if "documents" in tables else names[0]
            self._vs_ext_table_var.set(default_tbl)
            self._vs_on_external_table_select()

        self._run_threaded(work, "Inspect SQL / Dump file", "found", on_success=on_success)

    def _vs_on_external_table_select(self):
        tbl = self._vs_ext_table_var.get()
        meta = self._vs_ext_tables.get(tbl) or {}
        cols = meta.get("columns") or []
        id_col = "uuid" if "uuid" in cols else (meta.get("pk") if meta.get("pk") in cols else None)
        self._vs_populate_columns(
            cols,
            locked_id=id_col,
            use_review_defaults=(tbl == "documents" and "uuid" in cols),
        )
        self._vs_zip_name_var.set(f"{tbl.replace('.', '_')}_vector_snapshot")

    def _vs_refresh_sources(self):
        self._vs_folder_list.delete(0, tk.END)
        for folder in self.store.list_source_folders():
            self._vs_folder_list.insert(tk.END, folder)

    def _vs_on_backend_change(self):
        """Toggle service/model controls for local vs API and show the resolved default model."""
        from alr.common.llm_utils import get_default_embedding_model, embedding_model_repo_id

        method = self._vs_method_var.get().strip().lower()
        if method == "local":
            self._vs_service_cb.configure(state="disabled")
            self._vs_model_entry.configure(state="disabled")
            self._vs_model_hint.config(text=f"default: {embedding_model_repo_id}")
        else:
            self._vs_service_cb.configure(state="readonly")
            self._vs_model_entry.configure(state="normal")
            service = self._vs_service_var.get().strip()
            try:
                default_model = get_default_embedding_model(service)
            except Exception:
                default_model = "service default"
            self._vs_model_hint.config(text=f"(blank = {default_model})")

    def _vs_build_zip(self):
        from alr.common.vector_snapshot import (
            build_vector_snapshot_zip,
            build_table_vector_snapshot_zip,
            build_pg_dump_table_vector_snapshot_zip,
        )

        mode = self._vs_src_mode.get()
        snap_cols = [c for c in self._vs_current_cols if self._vs_snap_vars[c].get()]
        vec_cols = [c for c in self._vs_current_cols if self._vs_vec_vars[c].get()]
        if not vec_cols:
            messagebox.showinfo("No vector columns", "Tick 'Vec' on at least one column to vectorize.")
            return

        folders = []
        if mode == "review_db":
            sel_idx = self._vs_folder_list.curselection()
            folders = [self._vs_folder_list.get(i) for i in sel_idx]
            if not folders:
                messagebox.showinfo("No folders", "Select at least one storage folder first.")
                return
        else:
            if not self._vs_ext_resolved_path or not os.path.isfile(self._vs_ext_resolved_path):
                messagebox.showinfo("No file", "Choose a valid .sql, .dump, or .db file first.")
                return
            if not self._vs_ext_table_var.get():
                messagebox.showinfo("No table", "Select a table first.")
                return

        default_name = (self._vs_zip_name_var.get().strip() or "vector_snapshot")
        if not default_name.lower().endswith(".zip"):
            default_name += ".zip"

        os.makedirs(ALR_overviews_folder, exist_ok=True)
        out_path = filedialog.asksaveasfilename(
            title="Save Vector Snapshot Zip",
            defaultextension=".zip",
            initialdir=str(ALR_overviews_folder),
            initialfile=default_name,
            filetypes=[("ZIP archive", "*.zip")],
        )
        if not out_path:
            return


        method = self._vs_method_var.get().strip().lower()
        service = self._vs_service_var.get().strip() if method == "api" else None
        model = self._vs_model_var.get().strip() or None if method == "api" else None
        holder = {}

        def work(progress, should_cancel):
            if mode == "review_db":
                manifest = build_vector_snapshot_zip(
                    source_folders=folders,
                    snapshot_columns=snap_cols,
                    vector_columns=vec_cols,
                    zip_path=out_path,
                    db_path=self.store.db_path,
                    method=method,
                    service=service,
                    model=model,
                    progress_callback=progress,
                    should_cancel=should_cancel,
                )
            else:
                tbl = self._vs_ext_table_var.get()
                meta = self._vs_ext_tables.get(tbl) or {}
                cols = meta.get("columns") or []
                id_col = "uuid" if "uuid" in cols else (meta.get("pk") if meta.get("pk") in cols else None)
                lbl_col = "title" if "title" in cols else ("name" if "name" in cols else None)
                progress(text=f"Vectorizing table '{tbl}' ({len(vec_cols)} column(s))…")
                if self._vs_ext_is_sqlite:
                    manifest = build_table_vector_snapshot_zip(
                        source_db_path=self._vs_ext_resolved_path,
                        table_name=tbl,
                        snapshot_columns=snap_cols,
                        vector_columns=vec_cols,
                        zip_path=out_path,
                        id_column=id_col,
                        label_column=lbl_col,
                        method=method,
                        service=service,
                        model=model,
                    )
                else:
                    manifest = build_pg_dump_table_vector_snapshot_zip(
                        src_path=self._vs_ext_resolved_path,
                        table_name=tbl,
                        meta=meta,
                        snapshot_columns=snap_cols,
                        vector_columns=vec_cols,
                        zip_path=out_path,
                        id_column=id_col,
                        label_column=lbl_col,
                        method=method,
                        service=service,
                        model=model,
                    )
            holder["manifest"] = manifest
            return manifest["vector_count"]

        def on_success(_n):
            m = holder.get("manifest") or {}
            self._vs_zip_path_var.set(out_path)
            self._vs_show_zip_info(out_path, m)
            self._vs_build_status.config(
                text=f"Saved {Path(out_path).name} ({m.get('doc_count', 0)} rows, {m.get('vector_count', 0)} vectors)"
            )
            messagebox.showinfo(
                "Vector Snapshot Created",
                f"Created:\n{out_path}\n\n"
                f"Rows: {m.get('doc_count', 0)}\n"
                f"Vectors: {m.get('vector_count', 0)}\n"
                f"Vectorized columns: {', '.join(m.get('vector_columns', []))}",
            )

        self._run_threaded(work, "Build Vector Snapshot", "vectorized", on_success=on_success)

    def _vs_browse_zip(self):
        path = filedialog.askopenfilename(
            title="Select a Vector Snapshot Zip",
            initialdir=str(ALR_overviews_folder) if os.path.isdir(ALR_overviews_folder) else None,
            filetypes=[("ZIP archives", "*.zip")],
        )
        if not path:
            return
        self._vs_zip_path_var.set(path)
        self._vs_show_zip_info(path)

    def _vs_show_zip_info(self, path, manifest=None):
        from alr.common.vector_snapshot import read_snapshot_manifest
        try:
            m = manifest or read_snapshot_manifest(path)
            emb = m.get("embedding") or {}
            method = emb.get("method") or "unknown"
            service = emb.get("service")
            model = emb.get("model") or "unknown"
            backend_str = f"{method} / {service} / {model}" if service else f"{method} / {model}"
            self._vs_zip_info_lbl.config(
                text=(
                    f"Table: {m.get('table_name', 'documents')}  |  "
                    f"Rows: {m.get('doc_count', '?')}  |  Vectors: {m.get('vector_count', '?')}  |  "
                    f"Query backend (auto): {backend_str}"
                )
            )
        except Exception as e:
            self._vs_zip_info_lbl.config(text=f"Invalid snapshot zip: {e}")

    def _vs_run_query(self):
        from alr.common.vector_snapshot import query_vector_snapshot_zip

        zip_path = self._vs_zip_path_var.get().strip()
        query = self._vs_query_var.get().strip()
        if not zip_path or not os.path.isfile(zip_path):
            messagebox.showinfo("No zip selected", "Choose a valid vector snapshot .zip file first.")
            return
        if not query:
            messagebox.showinfo("Empty query", "Enter a query string to search.")
            return

        top_k = max(1, int(self._vs_topk_var.get() or 10))
        holder = {}

        def work(progress, should_cancel):
            progress(text=f"Searching '{Path(zip_path).name}' for top {top_k} match(es)…")
            holder["results"] = query_vector_snapshot_zip(zip_path, query, top_k=top_k)
            return len(holder["results"])

        def on_success(_n):
            rows = holder.get("results", [])
            self._vs_last_results = rows
            self._vs_res_tree.delete(*self._vs_res_tree.get_children())
            for r in rows:
                self._vs_res_tree.insert(
                    "", "end",
                    values=(r["score"], r["uuid"], r["title"], r["column"], r["content"].replace("\n", " ")),
                )
            self._vs_res_status.config(text=f"{len(rows)} result(s)")

        self._run_threaded(work, "Query Vector Snapshot", "found", on_success=on_success)

    def _vs_export_results(self, kind="xlsx"):
        if not self._vs_last_results:
            messagebox.showinfo("Nothing to export", "Run a query first.")
            return
        cols = ["score", "uuid", "title", "column", "content"]
        self._export_rows(cols, self._vs_last_results, "vector_snapshot_query_results", kind=kind)

    def _vs_open_in_viewer(self):
        if not self._vs_last_results:
            messagebox.showinfo("Nothing to view", "Run a query first.")
            return
        from alr.ui.desktop.query_result_viewer import open_query_result_viewer

        # Preserve ranked order while deduplicating documents
        seen = set()
        unique_uuids = []
        for r in self._vs_last_results:
            uid = r.get("uuid")
            if uid and uid not in seen:
                seen.add(uid)
                unique_uuids.append(uid)

        q_label = self._vs_query_var.get().strip()[:45]
        open_query_result_viewer(
            self.container,
            unique_uuids,
            title=f"Vector Snapshot Results — {q_label}",
        )

    def _build_help_tab(self, nb):
        tab = make_scrollable_tab(nb, "Guide")

        txt = tk.Text(tab, wrap="word", padx=14, pady=10, borderwidth=0,
                      background=ttk.Style().lookup("TFrame", "background") or "#f5f5f5")
        vsb = ttk.Scrollbar(tab, orient="vertical", command=txt.yview)
        txt.configure(yscrollcommand=vsb.set)
        vsb.pack(side="right", fill="y")
        txt.pack(side="left", fill="both", expand=True)

        txt.tag_configure("h1", font=("TkDefaultFont", 13, "bold"), spacing3=6)
        txt.tag_configure("h2", font=("TkDefaultFont", 10, "bold"), spacing1=10, spacing3=3)
        txt.tag_configure("body", font=("TkDefaultFont", 9), spacing3=2, lmargin1=6, lmargin2=6)

        txt.insert(tk.END, "Review Tool — feature guide\n", "h1")
        txt.insert(tk.END, "How to use each feature, with examples. All data lives in the shared "
                           "SQLite review database; storage spaces on disk stay untouched unless "
                           "a feature says otherwise.\n", "body")
        for title, body in self.HELP_SECTIONS:
            txt.insert(tk.END, f"\n{title}\n", "h2")
            txt.insert(tk.END, body + "\n", "body")
        txt.config(state="disabled")
        self.help_text = txt

    # ============================================================= Data Files
    def _build_data_files_tab(self, nb):
        tab = make_scrollable_tab(nb, "Data Files")

        self._df_managers = []      # one DataAnalyzeManager per loaded space
        self._df_space_folders = [] # their folder paths (as str)
        self._df_scan_root = None   # folder the spaces were scanned from (multi-space mode)
        self._df_path_space = {}    # file path -> space name (for multi-space labels)
        self._df_file_vars = {}     # path -> BooleanVar
        self._df_files = {}         # category -> [paths]
        self._df_merged = {}        # type_key -> DataFrame
        self._df_out_dir = None

        bar = ttk.Frame(tab)
        bar.pack(fill="x", padx=8, pady=6)
        ttk.Button(bar, text="Select storage space…", command=self._df_select_space).pack(side="left")
        ttk.Button(bar, text="Select folder (scan for spaces)…",
                   command=self._df_select_folder).pack(side="left", padx=6)
        ttk.Button(bar, text="Use space selected in 'Storage Spaces'",
                   command=self._df_use_selected_space).pack(side="left", padx=6)
        self.df_status = ttk.Label(bar, text="Select a storage space, or scan a folder holding several.")
        self.df_status.pack(side="left", padx=10)

        # Scrollable, per-category checkbox list (each kind identified separately).
        files_frame = ttk.LabelFrame(tab, text="Data files in the loaded storage space(s) (tick the ones to merge)")
        files_frame.pack(fill="both", expand=True, padx=8, pady=4)
        canvas = tk.Canvas(files_frame, highlightthickness=0, height=200)
        vsb = ttk.Scrollbar(files_frame, orient="vertical", command=canvas.yview)
        self._df_inner = ttk.Frame(canvas)
        canvas.configure(yscrollcommand=vsb.set)
        vsb.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        self._df_canvas_window = canvas.create_window((0, 0), window=self._df_inner, anchor="nw")
        self._df_inner.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>", lambda e: canvas.itemconfig(self._df_canvas_window, width=e.width))

        selbar = ttk.Frame(tab)
        selbar.pack(fill="x", padx=8)
        ttk.Button(selbar, text="Select all", command=lambda: self._df_toggle_all(True)).pack(side="left")
        ttk.Button(selbar, text="Clear all", command=lambda: self._df_toggle_all(False)).pack(side="left", padx=6)
        ttk.Button(selbar, text="Refresh", command=self._df_scan).pack(side="left", padx=6)

        act = ttk.Frame(tab)
        act.pack(fill="x", padx=8, pady=(6, 2))
        ttk.Button(act, text="Merge selected → folder…", command=self._df_merge).pack(side="left")
        ttk.Label(act, text="Preview group:").pack(side="left", padx=(12, 2))
        self.df_group_var = tk.StringVar()
        self.df_group_combo = ttk.Combobox(act, textvariable=self.df_group_var, width=28,
                                            state="readonly", values=[])
        self.df_group_combo.pack(side="left")
        self.df_group_combo.bind("<<ComboboxSelected>>", lambda e: self._df_preview_group())
        ttk.Button(act, text="Export group…", command=self._df_export).pack(side="left", padx=6)
        ttk.Button(act, text="Check & update SQL…", command=self._df_check_sql).pack(side="left", padx=6)

        prev = ttk.LabelFrame(tab, text="Merged preview (one row per document, newest run kept)")
        prev.pack(fill="both", expand=True, padx=8, pady=4)
        self.df_tree = ttk.Treeview(prev, show="headings", height=8)
        pv = ttk.Scrollbar(prev, orient="vertical", command=self.df_tree.yview)
        ph = ttk.Scrollbar(prev, orient="horizontal", command=self.df_tree.xview)
        self.df_tree.configure(yscrollcommand=pv.set, xscrollcommand=ph.set)
        pv.pack(side="right", fill="y")
        ph.pack(side="bottom", fill="x")
        self.df_tree.pack(side="left", fill="both", expand=True)
        self.df_preview_status = ttk.Label(tab, text="")
        self.df_preview_status.pack(anchor="w", padx=10, pady=(0, 6))

    def _df_set_spaces(self, folders, scan_root=None):
        """Load one or several storage spaces into the Data Files tab."""
        from alr.common.file_manager import DataAnalyzeManager
        self._df_managers = [DataAnalyzeManager(f) for f in folders]
        self._df_space_folders = [str(m.folder) for m in self._df_managers]
        self._df_scan_root = str(scan_root) if scan_root else None
        self._df_scan()

    def _df_set_space(self, folder):
        self._df_set_spaces([folder])

    def _df_select_space(self):
        folder = filedialog.askdirectory(title="Select a storage space folder")
        if folder:
            self._df_set_space(folder)

    def _df_select_folder(self):
        """
        Scan a selected folder for storage spaces — same recognition as the
        Storage Spaces tab — and list the data files of ALL spaces found.
        """
        folder = filedialog.askdirectory(title="Select a folder to scan for storage spaces")
        if not folder:
            return
        self.container.config(cursor="watch")
        self.container.update()
        try:
            spaces = detect_storage_spaces(folder)
        finally:
            self.container.config(cursor="")
        if not spaces:
            messagebox.showinfo(
                "No storage spaces found",
                "No storage spaces were recognized under the selected folder.\n"
                "Use 'Select storage space…' to load a single space directly.")
            return
        self._df_set_spaces([s.path for s in spaces], scan_root=folder)

    def _df_use_selected_space(self):
        s = self._selected_space()
        if s:
            self._df_set_space(s.path)

    def _df_scan(self):
        if not self._df_managers:
            return

        def work(progress, should_cancel):
            files = {c: [] for c in DATA_FILE_CATEGORIES}
            path_space = {}
            managers = self._df_managers
            for i, manager in enumerate(managers, 1):
                if should_cancel():
                    break
                space_name = os.path.basename(str(manager.folder).rstrip("/\\")) or str(manager.folder)
                progress(done=i - 1, total=len(managers),
                         text=f"Scanning data files in '{space_name}'  ({i}/{len(managers)})…")
                found = discover_space_data_files(manager)
                for cat in DATA_FILE_CATEGORIES:
                    for p in found.get(cat, []):
                        files[cat].append(p)
                        path_space[p] = space_name
            self._df_files = files
            self._df_path_space = path_space
            return sum(len(v) for v in files.values())

        self._run_threaded(work, "Scan data files", "found", on_success=lambda _n: self._df_render_scan())

    def _df_render_scan(self):
        """Rebuild the Data Files checkbox grid + preview from the last scan."""
        multi = len(self._df_managers) > 1
        for w in self._df_inner.winfo_children():
            w.destroy()
        self._df_file_vars = {}
        total = 0
        for cat in DATA_FILE_CATEGORIES:
            paths = self._df_files.get(cat, [])
            lf = ttk.LabelFrame(self._df_inner, text=f"{cat}  ({len(paths)})")
            lf.pack(fill="x", expand=True, padx=4, pady=3)
            if not paths:
                ttk.Label(lf, text="— none found —", foreground="#888").pack(anchor="w", padx=6, pady=2)
                continue
            for p in paths:
                var = tk.BooleanVar(value=True)
                self._df_file_vars[p] = var
                note = ("   (question-scored; not merged)"
                        if data_file_type_key(p).lower() == "question_scored_classification" else "")
                label = os.path.basename(p) + note
                if multi:
                    label = f"[{self._df_path_space.get(p, '?')}]  {label}"
                ttk.Checkbutton(lf, text=label, variable=var).pack(anchor="w", padx=6)
                total += 1

        # Clear any stale merged state from a previous space.
        self._df_merged = {}
        self.df_group_combo["values"] = []
        self.df_group_var.set("")
        self.df_tree.delete(*self.df_tree.get_children())
        self.df_tree["columns"] = ()
        self.df_preview_status.config(text="")
        if multi:
            root = os.path.basename((self._df_scan_root or "").rstrip("/\\")) or self._df_scan_root or ""
            where = f"{len(self._df_managers)} storage space(s)" + (f" under '{root}'" if root else "")
        else:
            where = os.path.basename(self._df_space_folders[0].rstrip("/\\")) or self._df_space_folders[0]
        self.df_status.config(text=f"{where}: {total} data file(s) found across {len(DATA_FILE_CATEGORIES)} categories.")

    def _df_toggle_all(self, value):
        for var in self._df_file_vars.values():
            var.set(value)

    def _df_selected_paths(self):
        return [p for p, v in self._df_file_vars.items() if v.get()]

    def _df_merge(self):
        """Merge selected files per fine 'same type' key into a user-chosen folder."""
        if not self._df_managers:
            messagebox.showinfo("No storage space", "Select a storage space first.")
            return
        selected = self._df_selected_paths()
        if not selected:
            messagebox.showinfo("Nothing selected", "Tick at least one data file to merge.")
            return

        groups = {}
        for p in selected:
            groups.setdefault(data_file_type_key(p), []).append(p)

        out_dir = filedialog.askdirectory(title="Choose a folder to write the merged file(s) into")
        if not out_dir:
            return
        self._df_out_dir = out_dir

        self.container.config(cursor="watch")
        self.container.update()
        merged, skipped, written = {}, [], []
        try:
            for type_key, paths in groups.items():
                if type_key.lower() == "question_scored_classification":
                    skipped.append(type_key)
                    continue
                df = merge_data_files(paths)
                if df is None or df.empty:
                    continue
                merged[type_key] = df
                out_path = os.path.join(out_dir, f"merged_{type_key}.xlsx")
                try:
                    df.to_excel(out_path, index=False)
                    written.append(out_path)
                except Exception as e:
                    messagebox.showerror("Merge", f"Could not write {out_path}:\n{e}")
        finally:
            self.container.config(cursor="")

        self._df_merged = merged
        self.df_group_combo["values"] = list(merged.keys())
        if merged:
            self.df_group_var.set(next(iter(merged)))
            self._df_preview_group()
        msg = f"Merged {len(merged)} group(s) of same-type files; wrote {len(written)} file(s) to:\n{out_dir}"
        if skipped:
            msg += f"\n\nSkipped (question-scored, multi-sheet — not per-document): {', '.join(skipped)}"
        if not merged and not skipped:
            msg = "No mergeable per-document tables were produced from the selected files."
        messagebox.showinfo("Merge complete", msg)

    def _df_preview_group(self):
        key = self.df_group_var.get()
        df = self._df_merged.get(key)
        if df is None:
            return
        cols = [str(c) for c in df.columns]
        rows = df.to_dict("records")
        self._fill_tree(self.df_tree, cols, rows, limit=2000)
        self.df_preview_status.config(
            text=f"{key}: {len(rows)} document row(s)"
                 + (" (showing first 2000)" if len(rows) > 2000 else ""))

    def _df_export(self):
        """Export the currently-previewed merged group (user picks path + format)."""
        key = self.df_group_var.get()
        df = self._df_merged.get(key)
        if df is None or df.empty:
            messagebox.showinfo("Nothing to export", "Merge some files and pick a group first.")
            return
        cols = [str(c) for c in df.columns]
        rows = df.to_dict("records")
        self._export_rows(cols, rows, f"merged_{key}")

    def _df_check_sql(self):
        """
        Compare each merged group against the SQL database and, where it isn't
        already reflected, offer to update it. DOI/classification data fills the
        matching columns (fill-if-empty); registry/log/evaluation data is offered
        as a full space sync (the canonical path for those).
        """
        if not self._df_merged:
            messagebox.showinfo("Nothing merged", "Merge some files first, then check against SQL.")
            return
        if not self._df_space_folders:
            return
        from alr.common.sql_store import register_custom_column

        store = self.store
        spaces = set(self._df_space_folders)
        docs = [d for d in store.list_documents() if (d.get("source_folder") or "") in spaces]
        by_uuid = {str(d.get("uuid")): d for d in docs}
        by_fname = {str(d.get("filename")): d for d in docs}

        def _match(val, key_kind):
            return by_uuid.get(str(val)) if key_kind == "uuid" else by_fname.get(str(val))

        report, pending_meta, pending_class, need_sync = [], [], [], []
        for type_key, df in self._df_merged.items():
            kind, col = sql_target_for_type(type_key)
            if kind == "skip" or df is None or df.empty:
                continue
            key_col = pick_key_column(df)
            key_kind = "uuid" if (key_col and str(key_col).strip().lower() == "uuid") else "filename"

            if kind == "metadata":
                missing = sum(
                    1 for _, r in df.iterrows()
                    if key_col and (_match(r.get(key_col), key_kind) or {}).get("doi_link", "") in (None, "", "nan"))
                report.append(f"• {type_key}: {missing} document(s) missing DOI/metadata in SQL")
                if missing:
                    pending_meta.append(df)
            elif kind == "classification":
                topic_cols = classification_topic_columns(df)
                missing = 0
                for _, r in df.iterrows():
                    d = _match(r.get(key_col), key_kind) if key_col else None
                    if d and classification_tags(r, topic_cols) and not str(d.get(col) or "").strip():
                        missing += 1
                report.append(f"• {type_key}: {missing} document(s) missing '{col}' in SQL")
                if missing:
                    pending_class.append((df, key_col, key_kind, col, topic_cols))
            else:  # sync
                report.append(f"• {type_key}: reflected in SQL by syncing the storage space")
                need_sync.append(type_key)

        if not report:
            messagebox.showinfo("Check SQL", "Nothing comparable was found in the merged groups.")
            return

        body = "Comparison of merged data against the SQL database:\n\n" + "\n".join(report)

        if pending_meta or pending_class:
            if messagebox.askyesno(
                    "Update SQL",
                    body + "\n\nApply the DOI/classification updates above to SQL now?\n"
                           "(fill-if-empty — values already in the database are never overwritten)"):
                updated = 0
                for (_df, _kc, _kk, col, _tc) in pending_class:
                    try:
                        register_custom_column(col, db_path=store.db_path)  # no-op for built-ins
                    except Exception:
                        pass
                for df in pending_meta:
                    try:
                        updated += store.merge_metadata_workbook(df)
                    except Exception as e:
                        messagebox.showerror("Update SQL", f"Metadata merge failed: {e}")
                for (df, key_col, key_kind, col, topic_cols) in pending_class:
                    for _, r in df.iterrows():
                        d = _match(r.get(key_col), key_kind) if key_col else None
                        if not d:
                            continue
                        tags = classification_tags(r, topic_cols)
                        if tags and not str(d.get(col) or "").strip():
                            store.update_document(d["uuid"], {col: tags})
                            updated += 1
                messagebox.showinfo("Update SQL", f"Applied {updated} update(s) to the SQL database.")
                self._refresh_all()
        else:
            messagebox.showinfo("Check SQL", body)

        folders = list(self._df_space_folders)
        if need_sync and messagebox.askyesno(
                "Sync storage space(s)",
                "Registry / log / evaluation data is reflected in SQL by syncing the whole "
                "storage space (it upserts document rows and fills DOI/evaluation/classification, "
                "never overwriting existing values).\n\n"
                f"Sync the {len(folders)} loaded space(s) now?"):

            def work(progress, should_cancel):
                synced = 0
                for i, folder in enumerate(folders, 1):
                    if should_cancel():
                        break
                    progress(done=i, total=len(folders),
                             text=f"[{i}/{len(folders)}] Syncing '{os.path.basename(folder)}' into the database…")
                    synced += sync_storage_to_sql(folder, db_path=store.db_path)
                return synced

            self._run_threaded(work, "Sync storage space(s)", "synced")

    # ================================================================ shared
    def _refresh_all(self):
        if hasattr(self, "review_view"):
            self.review_view.refresh()
        if hasattr(self, "filter_source"):
            self.filter_source["values"] = [""] + self.store.list_source_folders()
        if hasattr(self, "stats_label"):
            self._refresh_database_tab()
        if hasattr(self, "_vs_refresh_folders"):
            self._vs_refresh_folders()


def open_review_app(master=None):
    """Open the Review tool in its own window (Toplevel child, or standalone root)."""
    win = tk.Toplevel(master) if master is not None else tk.Tk()
    if master is None:
        # Standalone root: no main window installed the crash hooks for us.
        # (As a Toplevel, callback exceptions route to the main app's root.)
        crash_logger.install("Automated Literature Review — Review Tool")
        crash_logger.attach_to_tk(win)
    win.title("Automated Literature Review — Review Tool")
    win.geometry("1050x760")
    win.minsize(900, 640)  # keep the data-grid tabs from being crushed on resize
    # Same clam theme as the main tool (the theme is interpreter-wide, so a
    # Toplevel opened from the main app already has it; this covers the
    # standalone review_main.py launch).
    try:
        ttk.Style(win).theme_use("clam")
    except tk.TclError:
        pass
    ReviewApp(win)
    return win