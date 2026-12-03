"""
alr.ui.web.vector_snapshot_app
==============================

Standalone Streamlit UI for:
  1. Uploading a .sql / SQLite file, inspecting its tables & columns,
     selecting snapshot + vectorize columns, and building a portable .zip.
  2. Querying a built .zip archive using its recorded embedding backend.

Run with:
    streamlit run src/alr/ui/web/vector_snapshot_app.py
"""

from __future__ import annotations

import hashlib
import io
import sqlite3
import tempfile
from pathlib import Path

import pandas as pd
import streamlit as st

from alr.common.llm_utils import embedding_model_repo_id, get_default_embedding_model
from alr.common.vector_snapshot import (
    build_table_vector_snapshot_zip,
    query_vector_snapshot_zip,
    read_snapshot_manifest,
)
from alr.rag_builders.vector_db_updater import _current_backend

SQLITE_HEADER = b"SQLite format 3\x00"


def _materialize_sql_upload(file_bytes: bytes, file_hash: str) -> Path:
    """
    Persist an uploaded SQLite binary (.sql/.db/.sqlite) or plain-text .sql script
    into a cached temporary SQLite file and return its path.
    """
    cache_dir = Path(tempfile.gettempdir()) / "alr_st_sql_uploads"
    cache_dir.mkdir(parents=True, exist_ok=True)
    db_path = cache_dir / f"{file_hash}.db"
    if db_path.exists():
        return db_path

    if file_bytes.startswith(SQLITE_HEADER):
        db_path.write_bytes(file_bytes)
    else:
        sql_script = file_bytes.decode("utf-8", errors="replace")
        conn = sqlite3.connect(str(db_path))
        try:
            conn.executescript(sql_script)
            conn.commit()
        except Exception:
            conn.close()
            db_path.unlink(missing_ok=True)
            raise
        finally:
            conn.close()
    return db_path


def _inspect_sqlite_db(db_path: Path) -> dict[str, dict]:
    """Return {table_name: {'columns': [...], 'pk': str|None, 'row_count': int}}."""
    conn = sqlite3.connect(str(db_path))
    try:
        tables = [
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            ).fetchall()
        ]
        schema = {}
        for tbl in tables:
            info = conn.execute(f'PRAGMA table_info("{tbl}")').fetchall()
            cols = [r[1] for r in info]
            pk_cols = [r[1] for r in info if r[5]]
            row_count = conn.execute(f'SELECT COUNT(*) FROM "{tbl}"').fetchone()[0]
            schema[tbl] = {
                "columns": cols,
                "pk": pk_cols[0] if pk_cols else None,
                "row_count": row_count,
            }
        return schema
    finally:
        conn.close()


def _distinct_source_folders(db_path: Path, table_name: str) -> list[str]:
    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute(
            f'SELECT DISTINCT "source_folder" FROM "{table_name}" '
            f'WHERE "source_folder" IS NOT NULL AND TRIM("source_folder") != "" ORDER BY "source_folder"'
        ).fetchall()
        return [r[0] for r in rows]
    finally:
        conn.close()


def main():
    st.set_page_config(page_title="SQL Vector Snapshot & Search", layout="wide")
    st.title("SQL Vector Snapshot & Similarity Search")

    tab_build, tab_query = st.tabs([
        "1. Build Vector Snapshot (.zip)",
        "2. Query Vector Snapshot (.zip)",
    ])

    # ==================================================================
    # TAB 1: Upload .sql -> Select Table & Columns -> Build & Download Zip
    # ==================================================================
    with tab_build:
        uploaded_sql = st.file_uploader(
            "Upload SQL / SQLite file",
            type=["sql", "db", "sqlite", "sqlite3"],
            help="Supports both SQLite database files (.sql / .db / .sqlite) and .sql dump scripts.",
        )

        if not uploaded_sql:
            st.info("Upload a `.sql` or SQLite database file to inspect its tables and columns.")
        else:
            raw_bytes = uploaded_sql.getvalue()
            file_hash = hashlib.sha256(raw_bytes).hexdigest()[:16]
            try:
                db_path = _materialize_sql_upload(raw_bytes, file_hash)
                schema = _inspect_sqlite_db(db_path)
            except Exception as e:
                st.error(f"Could not read uploaded SQL file: {e}")
                st.stop()

            if not schema:
                st.warning("No user tables found in the uploaded SQL file.")
                st.stop()

            table_names = list(schema.keys())
            selected_table = st.selectbox(
                "Select SQL table",
                options=table_names,
                format_func=lambda t: f"{t}  ({schema[t]['row_count']} rows, {len(schema[t]['columns'])} columns)",
            )

            tbl_meta = schema[selected_table]
            cols = tbl_meta["columns"]

            # Optional storage-folder filter when the chosen table contains `source_folder`
            selected_folders = None
            if "source_folder" in cols:
                folders = _distinct_source_folders(db_path, selected_table)
                if folders:
                    selected_folders = st.multiselect(
                        "Filter by storage folder (`source_folder`)",
                        options=folders,
                        default=folders,
                    )

            # Auto-detect ID and display-label columns for result rows
            id_candidates = ["(SQLite rowid)"] + cols
            default_id = (
                "uuid" if "uuid" in cols
                else tbl_meta["pk"] if tbl_meta["pk"] in cols
                else "id" if "id" in cols
                else "(SQLite rowid)"
            )
            label_candidates = ["(None)"] + cols
            default_label = (
                "title" if "title" in cols
                else "name" if "name" in cols
                else "(None)"
            )

            meta_c1, meta_c2 = st.columns(2)
            with meta_c1:
                chosen_id = st.selectbox(
                    "Row identifier column",
                    options=id_candidates,
                    index=id_candidates.index(default_id),
                )
            with meta_c2:
                chosen_label = st.selectbox(
                    "Display title/label column (optional)",
                    options=label_candidates,
                    index=label_candidates.index(default_label),
                )

            id_col = None if chosen_id == "(SQLite rowid)" else chosen_id
            label_col = None if chosen_label == "(None)" else chosen_label

            # Column picker: Snap is a prerequisite for Vec
            st.subheader(f"Columns in `{selected_table}`")
            st.caption("`Snap` includes the column in `snapshot.db` and is required before enabling `Vec` (vectorization).")

            # Reset checkbox states when file or table changes
            state_scope = f"{file_hash}_{selected_table}"
            if st.session_state.get("_vs_scope") != state_scope:
                st.session_state["_vs_scope"] = state_scope
                for c in cols:
                    is_id = (c == id_col)
                    st.session_state[f"snap_{state_scope}_{c}"] = True
                    st.session_state[f"vec_{state_scope}_{c}"] = (not is_id and c != "source_folder")

            b1, b2, b3, _ = st.columns([1, 1, 1, 4])
            if b1.button("Snap: All"):
                for c in cols:
                    st.session_state[f"snap_{state_scope}_{c}"] = True
            if b2.button("Snap: None"):
                for c in cols:
                    if c != id_col:
                        st.session_state[f"snap_{state_scope}_{c}"] = False
                        st.session_state[f"vec_{state_scope}_{c}"] = False
            if b3.button("Vec: None"):
                for c in cols:
                    st.session_state[f"vec_{state_scope}_{c}"] = False

            grid = st.columns(3)
            snap_cols: list[str] = []
            vec_cols: list[str] = []
            for idx, c in enumerate(cols):
                is_locked_id = (c == id_col)
                if is_locked_id:
                    st.session_state[f"snap_{state_scope}_{c}"] = True
                    st.session_state[f"vec_{state_scope}_{c}"] = False

                with grid[idx % 3]:
                    row_c1, row_c2, row_c3 = st.columns([3, 1.3, 1.3])
                    row_c1.markdown(f"`{c}`")
                    snap_on = row_c2.checkbox(
                        "Snap",
                        key=f"snap_{state_scope}_{c}",
                        disabled=is_locked_id,
                    )
                    if not snap_on:
                        st.session_state[f"vec_{state_scope}_{c}"] = False
                    vec_on = row_c3.checkbox(
                        "Vec",
                        key=f"vec_{state_scope}_{c}",
                        disabled=(not snap_on or is_locked_id),
                    )
                    if snap_on:
                        snap_cols.append(c)
                    if snap_on and vec_on:
                        vec_cols.append(c)

            # Embedding backend selection
            st.subheader("Embedding Backend & Output Archive")
            cur_method, cur_service = _current_backend()
            e1, e2, e3, e4 = st.columns([1, 1.2, 1.8, 1.5])
            method = e1.selectbox(
                "Method",
                options=["api", "local"],
                index=0 if cur_method == "api" else 1,
            )
            services = ["BlaBla", "Chat AI", "DLR Ollama"]
            service = e2.selectbox(
                "Service",
                options=services,
                index=services.index(cur_service) if cur_service in services else 0,
                disabled=(method == "local"),
            )
            default_model_hint = (
                embedding_model_repo_id
                if method == "local"
                else get_default_embedding_model(service)
            )
            model_override = e3.text_input(
                "Model (optional)",
                value="",
                placeholder=f"Blank = {default_model_hint}",
                disabled=(method == "local"),
            )
            zip_stem = e4.text_input(
                "Zip file name",
                value=f"{selected_table}_vector_snapshot",
            )

            if st.button("Build Vector Snapshot (.zip)", type="primary"):
                if not vec_cols:
                    st.error("Tick `Vec` on at least one column to vectorize.")
                elif selected_folders is not None and len(selected_folders) == 0:
                    st.error("Select at least one `source_folder`.")
                else:
                    clean_name = (zip_stem.strip() or f"{selected_table}_vector_snapshot")
                    if not clean_name.lower().endswith(".zip"):
                        clean_name += ".zip"

                    with st.spinner(f"Building '{clean_name}' ({len(vec_cols)} column(s))…"):
                        try:
                            with tempfile.TemporaryDirectory() as out_tmp:
                                out_zip = Path(out_tmp) / clean_name
                                manifest = build_table_vector_snapshot_zip(
                                    source_db_path=db_path,
                                    table_name=selected_table,
                                    snapshot_columns=snap_cols,
                                    vector_columns=vec_cols,
                                    zip_path=out_zip,
                                    id_column=id_col,
                                    label_column=label_col,
                                    source_folders=selected_folders,
                                    method=method,
                                    service=service if method == "api" else None,
                                    model=model_override.strip() or None if method == "api" else None,
                                )
                                st.session_state["_built_zip_bytes"] = out_zip.read_bytes()
                                st.session_state["_built_zip_name"] = clean_name
                                st.session_state["_built_zip_manifest"] = manifest
                        except Exception as e:
                            st.error(f"Build failed: {e}")

            if "_built_zip_bytes" in st.session_state:
                m = st.session_state["_built_zip_manifest"]
                emb = m.get("embedding") or {}
                st.success(
                    f"Built `{st.session_state['_built_zip_name']}` — "
                    f"{m.get('doc_count', 0)} row(s), {m.get('vector_count', 0)} vector(s), "
                    f"model: `{emb.get('model', 'unknown')}`."
                )
                st.download_button(
                    label=f"Download {st.session_state['_built_zip_name']}",
                    data=st.session_state["_built_zip_bytes"],
                    file_name=st.session_state["_built_zip_name"],
                    mime="application/zip",
                )

    # ==================================================================
    # TAB 2: Upload Built Zip -> Similarity Search with Recorded Model
    # ==================================================================
    with tab_query:
        zip_sources = {}
        if "_built_zip_bytes" in st.session_state:
            built_label = f"Just built: {st.session_state['_built_zip_name']}"
            zip_sources[built_label] = st.session_state["_built_zip_bytes"]

        uploaded_zip = st.file_uploader(
            "Or upload an existing Vector Snapshot (.zip)",
            type=["zip"],
        )
        if uploaded_zip:
            zip_sources[f"Uploaded: {uploaded_zip.name}"] = uploaded_zip.getvalue()

        if not zip_sources:
            st.info("Build a vector snapshot in Tab 1 or upload an existing `.zip` archive above.")
        else:
            chosen_zip_label = st.selectbox("Active snapshot archive", options=list(zip_sources.keys()))
            active_zip_bytes = zip_sources[chosen_zip_label]
            zip_hash = hashlib.sha256(active_zip_bytes).hexdigest()[:16]

            cache_dir = Path(tempfile.gettempdir()) / "alr_st_zip_cache"
            cache_dir.mkdir(parents=True, exist_ok=True)
            cached_zip_path = cache_dir / f"{zip_hash}.zip"
            if not cached_zip_path.exists():
                cached_zip_path.write_bytes(active_zip_bytes)

            try:
                manifest = read_snapshot_manifest(cached_zip_path)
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
                f"Rows: **{manifest.get('doc_count', '?')}**  |  "
                f"Vectors: **{manifest.get('vector_count', '?')}**  |  "
                f"Vectorized columns: `{', '.join(manifest.get('vector_columns', []))}`  |  "
                f"Recorded query backend: `{backend_desc}`"
            )

            q1, q2 = st.columns([4, 1])
            query_text = q1.text_input("Similarity search query", placeholder="Enter search text…")
            top_k = q2.number_input("Top K", min_value=1, max_value=500, value=10, step=1)

            if st.button("Run Similarity Query", type="primary"):
                if not query_text.strip():
                    st.warning("Enter a query string first.")
                else:
                    with st.spinner("Embedding query with recorded backend and searching FAISS index…"):
                        try:
                            results = query_vector_snapshot_zip(
                                cached_zip_path,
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
                    df = pd.DataFrame(results)
                    st.dataframe(df, use_container_width=True, hide_index=True)

                    d1, d2, _ = st.columns([1, 1, 4])
                    d1.download_button(
                        "Download CSV",
                        data=df.to_csv(index=False).encode("utf-8"),
                        file_name="vector_query_results.csv",
                        mime="text/csv",
                    )
                    excel_buf = io.BytesIO()
                    df.to_excel(excel_buf, index=False, engine="openpyxl")
                    d2.download_button(
                        "Download Excel",
                        data=excel_buf.getvalue(),
                        file_name="vector_query_results.xlsx",
                        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    )


if __name__ == "__main__":
    main()