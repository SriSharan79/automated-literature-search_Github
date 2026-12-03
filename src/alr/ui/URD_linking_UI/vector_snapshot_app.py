"""
alr.ui.web.vector_snapshot_app
==============================

Combined Streamlit UI for:
  1. Large PostgreSQL `.sql` dump & SQLite database exploration:
     - Streaming byte-offset indexing & exact row counts
     - Table search, sorting (Name A-Z / Row Count High -> Low), and preview
     - Table DDL / Schema inspection
     - Standalone table export to PostgreSQL (`.sql`) or Excel (`.xlsx`)
  2. Vector Snapshot & Similarity Search (`.zip`):
     - Build filtered SQLite `snapshot.db` + per-cell FAISS vector index (`vectors.bin`)
       with `Snap` prerequisite for `Vec` and selectable embedding method/service/model
     - Query any built or uploaded `.zip` archive using its recorded embedding backend

Run with:
    PYTHONPATH=src streamlit run src/alr/ui/web/vector_snapshot_app.py
"""

from __future__ import annotations

import hashlib
import io
import os
import re
import sqlite3
import tempfile
from pathlib import Path
import shutil
import subprocess

import pandas as pd
import streamlit as st

from alr.common.llm_utils import embedding_model_repo_id, get_default_embedding_model
from alr.common.vector_snapshot import (
    build_pg_dump_table_vector_snapshot_zip,
    build_table_vector_snapshot_zip,
    query_vector_snapshot_zip,
    read_snapshot_manifest,
)
from alr.rag_builders.vector_db_updater import _current_backend

SQLITE_HEADER = b"SQLite format 3\x00"
PGDMP_HEADER = b"PGDMP"
EXCEL_MAX_ROWS = 1_048_575


# ---------------------------------------------------------------------------
# File / Dump Indexing Helpers
# ---------------------------------------------------------------------------
def _is_sqlite_file(file_path: str) -> bool:
    with open(file_path, "rb") as f:
        return f.read(16) == SQLITE_HEADER
    
def _is_pg_custom_dump(file_path: str) -> bool:
    with open(file_path, "rb") as f:
        return f.read(5) == PGDMP_HEADER


def _resolve_pg_custom_dump(dump_path: str, file_mtime: float) -> str:
    """
    Convert a PostgreSQL custom-format archive (`pg_dump -Fc` / `PGDMP`) to a
    cached plain-text `.sql` file via `pg_restore` so streaming offset indexing works.
    """
    pg_restore_bin = shutil.which("pg_restore")
    if not pg_restore_bin:
        raise RuntimeError(
            "This `.dump` file is in PostgreSQL custom archive format (`PGDMP`), "
            "which requires `pg_restore` (PostgreSQL client tools) to be installed and on PATH."
        )

    key = hashlib.sha256(f"{os.path.abspath(dump_path)}:{file_mtime}".encode("utf-8")).hexdigest()[:16]
    cache_dir = Path(tempfile.gettempdir()) / "alr_st_pgdmp_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    cached_sql = cache_dir / f"{key}_{Path(dump_path).stem}.sql"

    if not cached_sql.exists():
        proc = subprocess.run(
            [pg_restore_bin, "--no-owner", "--no-privileges", "-f", str(cached_sql), dump_path],
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0 or not cached_sql.exists():
            cached_sql.unlink(missing_ok=True)
            raise RuntimeError(f"`pg_restore` failed:\n{proc.stderr.strip()}")

    return str(cached_sql)

@st.cache_data(show_spinner="Indexing SQL file & counting table rows...")
def index_sql_dump(file_path: str, file_mtime: float) -> dict:
    """
    Streams a plain-text SQL dump line-by-line and records byte offsets for
    CREATE TABLE, COPY ... FROM stdin, INSERT INTO, ALTER TABLE, and CREATE INDEX,
    plus exact row counts per table without loading data into RAM.
    """
    tables: dict[str, dict] = {}
    create_re = re.compile(r"^CREATE TABLE(?:\s+IF NOT EXISTS)?\s+([^\s(]+)", re.IGNORECASE)
    copy_re = re.compile(r"^COPY\s+([^\s(]+)\s*\(([^)]+)\)\s+FROM\s+stdin;", re.IGNORECASE)
    insert_re = re.compile(r"^INSERT INTO\s+([^\s(]+)", re.IGNORECASE)
    alter_re = re.compile(r"^ALTER TABLE(?:\s+ONLY)?\s+([^\s;]+)", re.IGNORECASE)
    index_re = re.compile(r"^CREATE(?:\s+UNIQUE)?\s+INDEX\s+[^\s]+\s+ON\s+([^\s(]+)", re.IGNORECASE)

    in_copy_table = None
    copy_row_counter = 0

    with open(file_path, "rb") as f:
        while True:
            offset = f.tell()
            raw_line = f.readline()
            if not raw_line:
                break

            if in_copy_table is not None:
                if raw_line.rstrip(b"\r\n") == b"\\.":
                    tables[in_copy_table]["row_count"] = (
                        tables[in_copy_table].get("row_count", 0) + copy_row_counter
                    )
                    in_copy_table = None
                    copy_row_counter = 0
                else:
                    copy_row_counter += 1
                continue

            line = raw_line.decode("utf-8", errors="replace").strip()
            upper_line = line.upper()

            if upper_line.startswith("CREATE TABLE"):
                match = create_re.match(line)
                if match:
                    t_name = match.group(1).replace('"', "")
                    tables.setdefault(t_name, {"row_count": 0})["create_offset"] = offset

            elif upper_line.startswith("COPY ") and "FROM STDIN" in upper_line:
                match = copy_re.match(line)
                if match:
                    t_name = match.group(1).replace('"', "")
                    cols = [c.strip().replace('"', "") for c in match.group(2).split(",")]
                    entry = tables.setdefault(t_name, {"row_count": 0})
                    entry["copy_header_offset"] = offset
                    entry["copy_data_offset"] = f.tell()
                    entry["columns"] = cols
                    in_copy_table = t_name
                    copy_row_counter = 0

            elif upper_line.startswith("INSERT INTO"):
                match = insert_re.match(line)
                if match:
                    t_name = match.group(1).replace('"', "")
                    entry = tables.setdefault(t_name, {"row_count": 0})
                    if "insert_offset" not in entry:
                        entry["insert_offset"] = offset
                    entry["row_count"] = entry.get("row_count", 0) + 1

            elif upper_line.startswith("ALTER TABLE"):
                match = alter_re.match(line)
                if match:
                    t_name = match.group(1).replace('"', "")
                    tables.setdefault(t_name, {"row_count": 0}).setdefault("post_offsets", []).append(offset)

            elif upper_line.startswith("CREATE INDEX") or upper_line.startswith("CREATE UNIQUE INDEX"):
                match = index_re.match(line)
                if match:
                    t_name = match.group(1).replace('"', "")
                    tables.setdefault(t_name, {"row_count": 0}).setdefault("post_offsets", []).append(offset)

    # Backfill column names from CREATE TABLE when a table has no COPY header
    for t_name, entry in tables.items():
        if not entry.get("columns") and "create_offset" in entry:
            ddl = read_statement_block(file_path, entry["create_offset"])
            entry["columns"] = _parse_ddl_columns(ddl)

    return tables


def _parse_ddl_columns(ddl: str) -> list[str]:
    """Best-effort extraction of column names from a CREATE TABLE (...) block."""
    start = ddl.find("(")
    end = ddl.rfind(")")
    if start == -1 or end == -1 or end <= start:
        return []
    body = ddl[start + 1 : end]
    skip_prefixes = ("CONSTRAINT", "PRIMARY KEY", "FOREIGN KEY", "UNIQUE", "CHECK", "EXCLUDE")
    cols = []
    for raw_line in body.splitlines():
        line = raw_line.strip().rstrip(",")
        if not line or line.startswith("--"):
            continue
        if line.upper().startswith(skip_prefixes):
            continue
        col_token = line.split()[0].strip('"')
        if col_token:
            cols.append(col_token)
    return cols


@st.cache_data(show_spinner="Inspecting SQLite database...")
def index_sqlite_db(file_path: str, file_mtime: float) -> dict:
    """Return {table_name: {'columns': [...], 'pk': str|None, 'row_count': int, 'ddl': str}}."""
    conn = sqlite3.connect(file_path)
    try:
        rows = conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
        schema = {}
        for tbl, ddl in rows:
            info = conn.execute(f'PRAGMA table_info("{tbl}")').fetchall()
            cols = [r[1] for r in info]
            pk_cols = [r[1] for r in info if r[5]]
            row_count = conn.execute(f'SELECT COUNT(*) FROM "{tbl}"').fetchone()[0]
            schema[tbl] = {
                "columns": cols,
                "pk": pk_cols[0] if pk_cols else None,
                "row_count": row_count,
                "ddl": (ddl or "") + (";" if ddl and not ddl.strip().endswith(";") else ""),
            }
        return schema
    finally:
        conn.close()


def read_statement_block(file_path: str, offset: int) -> str:
    """Reads a multi-line SQL statement ending with ';' starting at `offset`."""
    lines = []
    with open(file_path, "rb") as f:
        f.seek(offset)
        for raw_line in f:
            line = raw_line.decode("utf-8", errors="replace")
            lines.append(line)
            if line.strip().endswith(";"):
                break
    return "".join(lines)


def read_copy_sample(file_path: str, offset: int, columns: list[str], max_rows: int) -> pd.DataFrame:
    """Reads up to `max_rows` tab-delimited rows from a PostgreSQL COPY block."""
    rows = []
    with open(file_path, "rb") as f:
        f.seek(offset)
        for raw_line in f:
            line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
            if line == r"\.":
                break
            values = [None if v == r"\N" else v for v in line.split("\t")]
            rows.append(values)
            if len(rows) >= max_rows:
                break

    if not rows:
        return pd.DataFrame(columns=columns)
    return pd.DataFrame(rows, columns=columns[: len(rows[0])])


def read_insert_sample(file_path: str, offset: int, max_rows: int) -> list[str]:
    """Reads up to `max_rows` raw INSERT lines if the dump did not use COPY."""
    samples = []
    with open(file_path, "rb") as f:
        f.seek(offset)
        for raw_line in f:
            line = raw_line.decode("utf-8", errors="replace").strip()
            if line.upper().startswith("INSERT INTO"):
                samples.append(line)
                if len(samples) >= max_rows:
                    break
            elif samples and not line.startswith("--"):
                break
    return samples


def read_sqlite_sample(file_path: str, table_name: str, max_rows: int) -> pd.DataFrame:
    conn = sqlite3.connect(file_path)
    try:
        return pd.read_sql_query(f'SELECT * FROM "{table_name}" LIMIT {int(max_rows)}', conn)
    finally:
        conn.close()


def _distinct_sqlite_folders(db_path: str, table_name: str) -> list[str]:
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(
            f'SELECT DISTINCT "source_folder" FROM "{table_name}" '
            f'WHERE "source_folder" IS NOT NULL AND TRIM("source_folder") != "" ORDER BY "source_folder"'
        ).fetchall()
        return [r[0] for r in rows]
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Table Export Helpers (.sql & .xlsx)
# ---------------------------------------------------------------------------
def export_single_table_to_sql(
    src_path: str,
    table_name: str,
    meta: dict,
    out_path: str,
    include_constraints: bool = True,
) -> tuple[int, float]:
    """Streams a single table's schema, data, and optional constraints into `out_path`."""
    exported_rows = 0
    schema_name = table_name.split(".")[0] if "." in table_name else None

    with open(src_path, "rb") as src, open(out_path, "wb") as dst:
        header = (
            f"-- Standalone Table Export: {table_name}\n"
            f"-- Source Dump: {os.path.basename(src_path)}\n"
            f"SET client_encoding = 'UTF8';\n"
            f"SET standard_conforming_strings = on;\n\n"
        )
        if schema_name and schema_name != "public":
            header += f"CREATE SCHEMA IF NOT EXISTS {schema_name};\n\n"
        dst.write(header.encode("utf-8"))

        if "create_offset" in meta:
            dst.write(b"-- Table Definition\n")
            src.seek(meta["create_offset"])
            for raw_line in src:
                dst.write(raw_line)
                if raw_line.decode("utf-8", errors="replace").strip().endswith(";"):
                    break
            dst.write(b"\n")

        if "copy_header_offset" in meta:
            dst.write(b"-- Table Data (COPY format)\n")
            src.seek(meta["copy_header_offset"])
            dst.write(src.readline())
            for raw_line in src:
                dst.write(raw_line)
                if raw_line.rstrip(b"\r\n") == b"\\.":
                    break
                exported_rows += 1
            dst.write(b"\n")

        elif "insert_offset" in meta:
            dst.write(b"-- Table Data (INSERT format)\n")
            target_prefix = f"INSERT INTO {table_name}".upper()
            target_prefix_quoted = f'INSERT INTO "{table_name}"'.upper()
            src.seek(meta["insert_offset"])
            for raw_line in src:
                decoded_upper = raw_line.decode("utf-8", errors="replace").strip().upper()
                if decoded_upper.startswith(target_prefix) or decoded_upper.startswith(target_prefix_quoted):
                    dst.write(raw_line)
                    exported_rows += 1
            dst.write(b"\n")

        if include_constraints and meta.get("post_offsets"):
            dst.write(b"-- Constraints & Indexes\n")
            for p_offset in meta["post_offsets"]:
                src.seek(p_offset)
                for raw_line in src:
                    dst.write(raw_line)
                    if raw_line.decode("utf-8", errors="replace").strip().endswith(";"):
                        break
                dst.write(b"\n")

    return exported_rows, os.path.getsize(out_path) / (1024**2)


def export_sqlite_table_to_sql(src_path: str, table_name: str, out_path: str) -> tuple[int, float]:
    """Dump a single SQLite table (DDL + INSERT statements) into `out_path`."""
    conn = sqlite3.connect(src_path)
    exported_rows = 0
    try:
        ddl_row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table_name,)
        ).fetchone()
        with open(out_path, "w", encoding="utf-8") as dst:
            dst.write(f"-- SQLite Table Export: {table_name}\nBEGIN TRANSACTION;\n")
            if ddl_row and ddl_row[0]:
                stmt = ddl_row[0].strip()
                dst.write(stmt + ("" if stmt.endswith(";") else ";") + "\n")
            cur = conn.execute(f'SELECT * FROM "{table_name}"')
            cols = [d[0] for d in cur.description]
            col_list = ", ".join(f'"{c}"' for c in cols)
            for row in cur:
                vals = []
                for v in row:
                    if v is None:
                        vals.append("NULL")
                    elif isinstance(v, (int, float)):
                        vals.append(str(v))
                    else:
                        escaped = str(v).replace("'", "''")
                        vals.append(f"'{escaped}'")
                dst.write(f'INSERT INTO "{table_name}" ({col_list}) VALUES ({", ".join(vals)});\n')
                exported_rows += 1
            dst.write("COMMIT;\n")
    finally:
        conn.close()
    return exported_rows, os.path.getsize(out_path) / (1024**2)


def export_single_table_to_excel(
    src_path: str,
    table_name: str,
    meta: dict,
    out_path: str,
    max_rows: int = EXCEL_MAX_ROWS,
    is_sqlite: bool = False,
) -> tuple[int, float]:
    """Streams rows from a SQL dump or SQLite table into an `.xlsx` file."""
    from openpyxl import Workbook

    wb = Workbook(write_only=True)
    ws = wb.create_sheet(title=table_name.split(".")[-1][:31])
    columns = meta.get("columns", [])
    if columns:
        ws.append(columns)

    exported_rows = 0

    if is_sqlite:
        conn = sqlite3.connect(src_path)
        try:
            cur = conn.execute(f'SELECT * FROM "{table_name}" LIMIT {int(max_rows)}')
            if not columns and cur.description:
                ws.append([d[0] for d in cur.description])
            for row in cur:
                ws.append(list(row))
                exported_rows += 1
        finally:
            conn.close()
    else:
        with open(src_path, "rb") as src:
            if "copy_data_offset" in meta:
                src.seek(meta["copy_data_offset"])
                for raw_line in src:
                    line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                    if line == r"\.":
                        break
                    row_vals = [None if v == r"\N" else v for v in line.split("\t")]
                    ws.append(row_vals)
                    exported_rows += 1
                    if exported_rows >= max_rows:
                        break
            elif "insert_offset" in meta:
                insert_vals_re = re.compile(r"VALUES\s*\((.+)\)\s*;", re.IGNORECASE)
                target_prefix = f"INSERT INTO {table_name}".upper()
                target_prefix_quoted = f'INSERT INTO "{table_name}"'.upper()
                src.seek(meta["insert_offset"])
                for raw_line in src:
                    decoded = raw_line.decode("utf-8", errors="replace").strip()
                    upper_dec = decoded.upper()
                    if upper_dec.startswith(target_prefix) or upper_dec.startswith(target_prefix_quoted):
                        m = insert_vals_re.search(decoded)
                        if m:
                            raw_vals = [v.strip().strip("'") for v in m.group(1).split(",")]
                            ws.append([None if v.upper() == "NULL" else v for v in raw_vals])
                            exported_rows += 1
                            if exported_rows >= max_rows:
                                break

    wb.save(out_path)
    return exported_rows, os.path.getsize(out_path) / (1024**2)


# ---------------------------------------------------------------------------
# Main Streamlit UI
# ---------------------------------------------------------------------------
def main():
    st.set_page_config(page_title="SQL Dump Explorer & Vector Snapshot", layout="wide")

    if "active_sql_path" not in st.session_state:
        st.session_state.active_sql_path = ""
    if "last_exported_path" not in st.session_state:
        st.session_state.last_exported_path = ""

    st.title("🐘 SQL Dump Explorer & Vector Snapshot Studio")
    st.caption(
        "Explore multi-GB PostgreSQL `.sql` dumps or SQLite databases, export standalone tables, "
        "build column-level FAISS vector `.zip` packages, and run similarity queries."
    )

    # ------------------------------------------------------------------
    # Sidebar: File Loader (Path or Upload) + Table Browser
    # ------------------------------------------------------------------
    with st.sidebar:
        st.header("1. Load `.sql` / SQLite File")
        load_mode = st.radio(
            "Source:",
            ["Local file path (recommended for large dumps)", "Upload file (<200 MB)"],
            label_visibility="collapsed",
        )

        if load_mode.startswith("Local"):
            user_input_path = st.text_input(
                "Full path to `.sql` / `.dump` / `.db` file:",
                value=st.session_state.active_sql_path,
                placeholder=r"C:\dumps\my_database.dump",
            ).strip().strip('"')
            if user_input_path != st.session_state.active_sql_path:
                st.session_state.active_sql_path = user_input_path
                st.session_state.last_exported_path = ""
        else:
            up_file = st.file_uploader(
                "Upload `.sql` / `.dump` / `.db` / `.sqlite`:",
                type=["sql", "dump", "db", "sqlite", "sqlite3"],
            )
            if up_file is not None:
                raw_bytes = up_file.getvalue()
                h = hashlib.sha256(raw_bytes).hexdigest()[:16]
                cache_dir = Path(tempfile.gettempdir()) / "alr_st_sql_uploads"
                cache_dir.mkdir(parents=True, exist_ok=True)
                cached_path = cache_dir / f"{h}_{up_file.name}"
                if not cached_path.exists():
                    cached_path.write_bytes(raw_bytes)
                if str(cached_path) != st.session_state.active_sql_path:
                    st.session_state.active_sql_path = str(cached_path)
                    st.session_state.last_exported_path = ""

        file_path = st.session_state.active_sql_path
        preview_rows = st.slider("Sample rows to preview:", min_value=10, max_value=500, value=50, step=10)

    # Top-level split so users can also query an existing .zip even without loading a .sql file
    main_explore, main_query_zip = st.tabs([
        "🗄️ Explore, Export & Build Vector Snapshot",
        "🔍 Query Vector Snapshot (.zip)",
    ])

    # ==================================================================
    # WORKSPACE 1: SQL Dump / SQLite Explorer + Export + Vector Builder
    # ==================================================================
    with main_explore:
        if not file_path:
            st.info("👈 Enter a path or upload a `.sql` / SQLite file in the sidebar to inspect its tables and row counts.")
        else:
            raw_size_bytes = os.path.getsize(file_path)
            file_size_label = (
                f"{raw_size_bytes / (1024**3):.2f} GB"
                if raw_size_bytes >= 1024**3
                else f"{raw_size_bytes / (1024**2):.2f} MB"
            )
            raw_mtime = os.path.getmtime(file_path)
            is_pg_custom = _is_pg_custom_dump(file_path)

            if is_pg_custom:
                try:
                    with st.spinner("Converting PostgreSQL custom `.dump` (`PGDMP`) via `pg_restore`…"):
                        file_path = _resolve_pg_custom_dump(file_path, raw_mtime)
                except Exception as e:
                    st.error(str(e))
                    st.stop()

            file_mtime = os.path.getmtime(file_path)
            is_sqlite = _is_sqlite_file(file_path)

            tables = (
                index_sqlite_db(file_path, file_mtime)
                if is_sqlite
                else index_sql_dump(file_path, file_mtime)
            )

            if not tables:
                st.warning("No tables were found in this file.")
            else:
                total_db_rows = sum(t.get("row_count", 0) for t in tables.values())

                with st.sidebar:
                    kind_badge = "SQLite DB" if is_sqlite else "PostgreSQL Dump"
                    st.success(
                        f"**File:** `{os.path.basename(file_path)}` ({file_size_label}, {kind_badge})\n\n"
                        f"**Tables:** {len(tables):,} | **Total Rows:** {total_db_rows:,}"
                    )
                    st.header("2. Select a Table")
                    search_query = st.text_input("Filter table names:", placeholder="e.g., documents, users...")
                    sort_by = st.radio("Sort tables by:", ["Name (A–Z)", "Row Count (High → Low)"], horizontal=True)

                    matching = [t for t in tables.keys() if search_query.lower() in t.lower()]
                    if sort_by == "Row Count (High → Low)":
                        filtered_tables = sorted(matching, key=lambda t: tables[t].get("row_count", 0), reverse=True)
                    else:
                        filtered_tables = sorted(matching)

                    selected_table = st.radio(
                        f"Matching tables ({len(filtered_tables)}):",
                        filtered_tables,
                        format_func=lambda t: f"{t} ({tables[t].get('row_count', 0):,} rows)",
                        label_visibility="collapsed",
                    )

                if selected_table:
                    meta = tables[selected_table]
                    row_count = meta.get("row_count", 0)
                    cols = meta.get("columns", [])
                    col_count = len(cols)

                    st.subheader(f"Table: `{selected_table}`")
                    m1, m2, m3 = st.columns(3)
                    m1.metric("Total Rows in File", f"{row_count:,}")
                    m2.metric("Detected Columns", f"{col_count}" if col_count else "See DDL")
                    m3.metric(
                        "Volume Warning",
                        "High Volume (>100k rows)" if row_count >= 100_000 else "Standard Size",
                    )

                    if row_count >= 100_000:
                        st.warning(
                            f"⚠️ **High Row Count Detected:** `{selected_table}` contains **{row_count:,} rows**. "
                            f"Only the first **{min(preview_rows, row_count):,} rows** are shown in Data Preview."
                        )

                    tab_data, tab_schema, tab_export, tab_vec = st.tabs([
                        "📊 Data Preview",
                        "🏗️ Table Schema (DDL)",
                        "💾 Export Table",
                        "🧬 Vector Snapshot (.zip)",
                    ])

                    # --------------------------------------------------
                    # TAB A: Data Preview
                    # --------------------------------------------------
                    with tab_data:
                        if is_sqlite:
                            df = read_sqlite_sample(file_path, selected_table, preview_rows)
                            if df.empty:
                                st.info("This table has 0 rows.")
                            else:
                                st.write(f"Showing **{len(df):,}** of **{row_count:,}** total rows:")
                                st.dataframe(df, use_container_width=True)
                        elif "copy_data_offset" in meta:
                            df = read_copy_sample(
                                file_path,
                                meta["copy_data_offset"],
                                cols,
                                preview_rows,
                            )
                            if df.empty:
                                st.info("This table exists in the dump, but it has 0 rows.")
                            else:
                                st.write(f"Showing **{len(df):,}** of **{row_count:,}** total rows:")
                                st.dataframe(df, use_container_width=True)
                        elif "insert_offset" in meta:
                            st.info(f"This dump uses `INSERT INTO` statements ({row_count:,} total rows). Sample lines:")
                            inserts = read_insert_sample(file_path, meta["insert_offset"], preview_rows)
                            st.code("\n".join(inserts), language="sql")
                        else:
                            st.info("No data block (`COPY` or `INSERT`) was found for this table (schema-only table).")

                    # --------------------------------------------------
                    # TAB B: Table Schema (DDL)
                    # --------------------------------------------------
                    with tab_schema:
                        if is_sqlite:
                            st.code(meta.get("ddl") or "No DDL recorded.", language="sql")
                        elif "create_offset" in meta:
                            ddl = read_statement_block(file_path, meta["create_offset"])
                            st.code(ddl, language="sql")
                        else:
                            st.warning("`CREATE TABLE` statement not found for this entry.")

                    # --------------------------------------------------
                    # TAB C: Export Table (.sql or .xlsx)
                    # --------------------------------------------------
                    with tab_export:
                        export_format = st.radio(
                            "Select export format:",
                            ["PostgreSQL / SQLite (.sql)", "Excel (.xlsx)"],
                            horizontal=True,
                            key=f"fmt_{selected_table}",
                        )

                        default_dir = os.path.dirname(file_path)
                        base_filename = selected_table.replace(".", "_")

                        if export_format == "PostgreSQL / SQLite (.sql)":
                            st.markdown(
                                f"Extract **`{selected_table}`** (**{row_count:,} rows**) into a standalone `.sql` file."
                            )
                            default_out_path = os.path.join(default_dir, f"{base_filename}.sql")
                            out_path = st.text_input(
                                "Output `.sql` file path:",
                                value=default_out_path,
                                key=f"export_sql_path_{selected_table}",
                            ).strip().strip('"')

                            include_constraints = True
                            if not is_sqlite:
                                include_constraints = st.checkbox(
                                    "Include Primary Keys, Foreign Keys, and Indexes (`ALTER TABLE` / `CREATE INDEX`)",
                                    value=True,
                                    key=f"constraints_{selected_table}",
                                )

                            if st.button("🚀 Export Table to `.sql` File", type="primary"):
                                if os.path.abspath(out_path) == os.path.abspath(file_path):
                                    st.error("Output path cannot overwrite the source `.sql` file.")
                                else:
                                    with st.spinner(f"Exporting {row_count:,} rows to `{os.path.basename(out_path)}`..."):
                                        if is_sqlite:
                                            exported_count, size_mb = export_sqlite_table_to_sql(
                                                file_path, selected_table, out_path
                                            )
                                        else:
                                            exported_count, size_mb = export_single_table_to_sql(
                                                file_path,
                                                selected_table,
                                                meta,
                                                out_path,
                                                include_constraints=include_constraints,
                                            )
                                    st.session_state.last_exported_path = out_path
                                    st.success(
                                        f"✅ Exported **`{selected_table}`** ({exported_count:,} rows, **{size_mb:.2f} MB**) "
                                        f"to:\n`{out_path}`"
                                    )

                        else:
                            if row_count > EXCEL_MAX_ROWS:
                                st.warning(
                                    f"⚠️ Excel supports a maximum of **{EXCEL_MAX_ROWS:,} data rows** per sheet. "
                                    f"Only the first **{EXCEL_MAX_ROWS:,}** rows will be exported."
                                )

                            default_xlsx_path = os.path.join(default_dir, f"{base_filename}.xlsx")
                            xlsx_out_path = st.text_input(
                                "Output `.xlsx` file path:",
                                value=default_xlsx_path,
                                key=f"export_xlsx_path_{selected_table}",
                            ).strip().strip('"')

                            max_excel_rows = st.number_input(
                                "Max rows to export to Excel:",
                                min_value=1,
                                max_value=EXCEL_MAX_ROWS,
                                value=min(row_count, EXCEL_MAX_ROWS) if row_count > 0 else 1000,
                                step=10000,
                                key=f"max_xlsx_{selected_table}",
                            )

                            if st.button("📊 Export Table to Excel (`.xlsx`)", type="primary"):
                                with st.spinner(f"Writing up to {max_excel_rows:,} rows to `{os.path.basename(xlsx_out_path)}`..."):
                                    exported_count, size_mb = export_single_table_to_excel(
                                        file_path,
                                        selected_table,
                                        meta,
                                        xlsx_out_path,
                                        max_rows=int(max_excel_rows),
                                        is_sqlite=is_sqlite,
                                    )
                                st.session_state.last_exported_path = xlsx_out_path
                                st.success(
                                    f"✅ Exported **`{selected_table}`** ({exported_count:,} rows, **{size_mb:.2f} MB**) "
                                    f"to:\n`{xlsx_out_path}`"
                                )

                        if st.session_state.last_exported_path and os.path.isfile(st.session_state.last_exported_path):
                            st.divider()
                            exported_file = st.session_state.last_exported_path
                            is_sql_out = exported_file.lower().endswith(".sql")
                            st.write(f"**Ready:** `{exported_file}`")

                            col_open, col_dl = st.columns(2)
                            if is_sql_out:
                                with col_open:
                                    if st.button("🔍 Open Exported `.sql` File in This UI"):
                                        st.session_state.active_sql_path = exported_file
                                        st.session_state.last_exported_path = ""
                                        st.rerun()

                            with col_dl:
                                if os.path.getsize(exported_file) < 200 * 1024**2:
                                    mime_type = (
                                        "application/sql"
                                        if is_sql_out
                                        else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
                                    )
                                    with open(exported_file, "rb") as f_dl:
                                        st.download_button(
                                            label=f"⬇️ Download {os.path.basename(exported_file)}",
                                            data=f_dl,
                                            file_name=os.path.basename(exported_file),
                                            mime=mime_type,
                                        )

                    # --------------------------------------------------
                    # TAB D: Build Vector Snapshot (.zip)
                    # --------------------------------------------------
                    with tab_vec:
                        if not cols:
                            st.warning("No columns could be detected for this table.")
                        elif row_count == 0:
                            st.info("This table has 0 rows; nothing to vectorize.")
                        else:
                            selected_folders = None
                            if is_sqlite and "source_folder" in cols:
                                folders = _distinct_sqlite_folders(file_path, selected_table)
                                if folders:
                                    selected_folders = st.multiselect(
                                        "Filter by storage folder (`source_folder`)",
                                        options=folders,
                                        default=folders,
                                        key=f"vec_folders_{selected_table}",
                                    )

                            id_candidates = ["(Row number)"] + cols
                            default_id = (
                                "uuid" if "uuid" in cols
                                else meta.get("pk") if meta.get("pk") in cols
                                else "id" if "id" in cols
                                else "(Row number)"
                            )
                            label_candidates = ["(None)"] + cols
                            default_label = (
                                "title" if "title" in cols
                                else "name" if "name" in cols
                                else "(None)"
                            )

                            mc1, mc2 = st.columns(2)
                            chosen_id = mc1.selectbox(
                                "Row identifier column:",
                                options=id_candidates,
                                index=id_candidates.index(default_id),
                                key=f"id_col_{selected_table}",
                            )
                            chosen_label = mc2.selectbox(
                                "Display title/label column (optional):",
                                options=label_candidates,
                                index=label_candidates.index(default_label),
                                key=f"lbl_col_{selected_table}",
                            )

                            id_col = None if chosen_id == "(Row number)" else chosen_id
                            label_col = None if chosen_label == "(None)" else chosen_label

                            st.markdown(f"**Columns in `{selected_table}`**")
                            st.caption("`Snap` includes the column in `snapshot.db` and is a prerequisite for `Vec` (vectorization).")

                            scope = f"{file_path}_{file_mtime}_{selected_table}"
                            if st.session_state.get("_vs_scope") != scope:
                                st.session_state["_vs_scope"] = scope
                                for c in cols:
                                    st.session_state[f"snap_{scope}_{c}"] = True
                                    st.session_state[f"vec_{scope}_{c}"] = (
                                        c != id_col and c != "source_folder"
                                    )

                            b1, b2, b3, _ = st.columns([1, 1, 1, 4])
                            if b1.button("Snap: All", key=f"snap_all_{selected_table}"):
                                for c in cols:
                                    st.session_state[f"snap_{scope}_{c}"] = True
                            if b2.button("Snap: None", key=f"snap_none_{selected_table}"):
                                for c in cols:
                                    if c != id_col:
                                        st.session_state[f"snap_{scope}_{c}"] = False
                                        st.session_state[f"vec_{scope}_{c}"] = False
                            if b3.button("Vec: None", key=f"vec_none_{selected_table}"):
                                for c in cols:
                                    st.session_state[f"vec_{scope}_{c}"] = False

                            grid = st.columns(3)
                            snap_cols: list[str] = []
                            vec_cols: list[str] = []
                            for idx, c in enumerate(cols):
                                is_locked_id = (c == id_col)
                                if is_locked_id:
                                    st.session_state[f"snap_{scope}_{c}"] = True
                                    st.session_state[f"vec_{scope}_{c}"] = False

                                with grid[idx % 3]:
                                    rc1, rc2, rc3 = st.columns([3, 1.3, 1.3])
                                    rc1.markdown(f"`{c}`")
                                    snap_on = rc2.checkbox(
                                        "Snap",
                                        key=f"snap_{scope}_{c}",
                                        disabled=is_locked_id,
                                    )
                                    if not snap_on:
                                        st.session_state[f"vec_{scope}_{c}"] = False
                                    vec_on = rc3.checkbox(
                                        "Vec",
                                        key=f"vec_{scope}_{c}",
                                        disabled=(not snap_on or is_locked_id),
                                    )
                                    if snap_on:
                                        snap_cols.append(c)
                                    if snap_on and vec_on:
                                        vec_cols.append(c)

                            st.divider()
                            st.markdown("**Embedding Backend & Output `.zip`**")
                            cur_method, cur_service = _current_backend()
                            e1, e2, e3 = st.columns([1, 1.2, 2])
                            method = e1.selectbox(
                                "Method:",
                                options=["api", "local"],
                                index=0 if cur_method == "api" else 1,
                                key=f"emb_method_{selected_table}",
                            )
                            services = ["BlaBla", "Chat AI", "DLR Ollama"]
                            service = e2.selectbox(
                                "Service:",
                                options=services,
                                index=services.index(cur_service) if cur_service in services else 0,
                                disabled=(method == "local"),
                                key=f"emb_service_{selected_table}",
                            )
                            default_model_hint = (
                                embedding_model_repo_id
                                if method == "local"
                                else get_default_embedding_model(service)
                            )
                            model_override = e3.text_input(
                                "Model (optional):",
                                value="",
                                placeholder=f"Blank = {default_model_hint}",
                                disabled=(method == "local"),
                                key=f"emb_model_{selected_table}",
                            )

                            default_zip_path = os.path.join(
                                os.path.dirname(file_path),
                                f"{selected_table.replace('.', '_')}_vector_snapshot.zip",
                            )
                            zip_out_path = st.text_input(
                                "Output `.zip` file path:",
                                value=default_zip_path,
                                key=f"zip_out_{selected_table}",
                            ).strip().strip('"')

                            if st.button("🧬 Build Vector Snapshot (.zip)", type="primary"):
                                if not vec_cols:
                                    st.error("Tick `Vec` on at least one column to vectorize.")
                                elif selected_folders is not None and len(selected_folders) == 0:
                                    st.error("Select at least one `source_folder`.")
                                else:
                                    final_zip = zip_out_path if zip_out_path.lower().endswith(".zip") else zip_out_path + ".zip"
                                    with st.spinner(f"Building '{os.path.basename(final_zip)}' ({len(vec_cols)} column(s))…"):
                                        try:
                                            if is_sqlite:
                                                manifest = build_table_vector_snapshot_zip(
                                                    source_db_path=file_path,
                                                    table_name=selected_table,
                                                    snapshot_columns=snap_cols,
                                                    vector_columns=vec_cols,
                                                    zip_path=final_zip,
                                                    id_column=id_col,
                                                    label_column=label_col,
                                                    source_folders=selected_folders,
                                                    method=method,
                                                    service=service if method == "api" else None,
                                                    model=model_override.strip() or None if method == "api" else None,
                                                )
                                            else:
                                                manifest = build_pg_dump_table_vector_snapshot_zip(
                                                    src_path=file_path,
                                                    table_name=selected_table,
                                                    meta=meta,
                                                    snapshot_columns=snap_cols,
                                                    vector_columns=vec_cols,
                                                    zip_path=final_zip,
                                                    id_column=id_col,
                                                    label_column=label_col,
                                                    method=method,
                                                    service=service if method == "api" else None,
                                                    model=model_override.strip() or None if method == "api" else None,
                                                )
                                            st.session_state["_active_zip_path"] = final_zip
                                            st.session_state["_built_zip_manifest"] = manifest
                                        except Exception as e:
                                            st.error(f"Build failed: {e}")

                            built_zip = st.session_state.get("_active_zip_path")
                            if built_zip and os.path.isfile(built_zip) and "_built_zip_manifest" in st.session_state:
                                m = st.session_state["_built_zip_manifest"]
                                emb = m.get("embedding") or {}
                                st.success(
                                    f"✅ Built `{built_zip}` — **{m.get('doc_count', 0):,}** row(s), "
                                    f"**{m.get('vector_count', 0):,}** vector(s), model: `{emb.get('model', 'unknown')}`."
                                )
                                if os.path.getsize(built_zip) < 200 * 1024**2:
                                    with open(built_zip, "rb") as f_z:
                                        st.download_button(
                                            label=f"⬇️ Download {os.path.basename(built_zip)}",
                                            data=f_z,
                                            file_name=os.path.basename(built_zip),
                                            mime="application/zip",
                                        )

    # ==================================================================
    # WORKSPACE 2: Query Any Built or Selected Vector Snapshot (.zip)
    # ==================================================================
    with main_query_zip:
        q_src_mode = st.radio(
            "Snapshot `.zip` source:",
            ["Local `.zip` path", "Upload `.zip` archive"],
            horizontal=True,
        )

        active_zip: str | None = None
        if q_src_mode.startswith("Local"):
            zip_path_input = st.text_input(
                "Path to Vector Snapshot `.zip`:",
                value=st.session_state.get("_active_zip_path", ""),
                placeholder=r"C:\dumps\documents_vector_snapshot.zip",
            ).strip().strip('"')
            if zip_path_input:
                if os.path.isfile(zip_path_input):
                    active_zip = zip_path_input
                    st.session_state["_active_zip_path"] = zip_path_input
                else:
                    st.error(f"Zip file not found: `{zip_path_input}`")
        else:
            up_zip = st.file_uploader("Upload Vector Snapshot (`.zip`)", type=["zip"])
            if up_zip is not None:
                z_bytes = up_zip.getvalue()
                zh = hashlib.sha256(z_bytes).hexdigest()[:16]
                z_cache = Path(tempfile.gettempdir()) / "alr_st_zip_cache"
                z_cache.mkdir(parents=True, exist_ok=True)
                cached_z = z_cache / f"{zh}.zip"
                if not cached_z.exists():
                    cached_z.write_bytes(z_bytes)
                active_zip = str(cached_z)

        if not active_zip:
            st.info("Build a vector snapshot in the first tab or select an existing `.zip` file above.")
        else:
            try:
                manifest = read_snapshot_manifest(active_zip)
            except Exception as e:
                st.error(f"Invalid snapshot archive: {e}")
                st.stop()

            emb = manifest.get("embedding") or {}
            backend_desc = (
                f"{emb.get('method', '?')} / {emb.get('service')} / {emb.get('model', '?')}"
                if emb.get("service")
                else f"{emb.get('method', '?')} / {emb.get('model', '?')}"
            )
            st.caption(
                f"Table: `{manifest.get('table_name', 'documents')}`  |  "
                f"Rows: **{manifest.get('doc_count', '?'):,}**  |  "
                f"Vectors: **{manifest.get('vector_count', '?'):,}**  |  "
                f"Vectorized columns: `{', '.join(manifest.get('vector_columns', []))}`  |  "
                f"Recorded query backend: `{backend_desc}`"
            )

            q1, q2 = st.columns([4, 1])
            query_text = q1.text_input("Similarity search query:", placeholder="Enter search text…")
            top_k = q2.number_input("Top K:", min_value=1, max_value=500, value=10, step=1)

            if st.button("Run Similarity Query", type="primary"):
                if not query_text.strip():
                    st.warning("Enter a query string first.")
                else:
                    with st.spinner("Embedding query with recorded backend and searching FAISS index…"):
                        try:
                            results = query_vector_snapshot_zip(
                                active_zip,
                                query=query_text,
                                top_k=int(top_k),
                            )
                            st.session_state["_st_query_results"] = results
                        except Exception as e:
                            st.error(f"Query failed: {e}")

            if "_st_query_results" in st.session_state:
                results = st.session_state["_st_query_results"]
                if not results:
                    st.info("No matching vectors returned.")
                else:
                    df_res = pd.DataFrame(results)
                    st.dataframe(df_res, use_container_width=True, hide_index=True)

                    d1, d2, _ = st.columns([1, 1, 4])
                    d1.download_button(
                        "⬇️ Download CSV",
                        data=df_res.to_csv(index=False).encode("utf-8"),
                        file_name="vector_query_results.csv",
                        mime="text/csv",
                    )
                    excel_buf = io.BytesIO()
                    df_res.to_excel(excel_buf, index=False, engine="openpyxl")
                    d2.download_button(
                        "⬇️ Download Excel",
                        data=excel_buf.getvalue(),
                        file_name="vector_query_results.xlsx",
                        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    )


if __name__ == "__main__":
    main()