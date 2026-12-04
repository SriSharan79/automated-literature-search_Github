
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