import os
import re
import pandas as pd
import streamlit as st

st.set_page_config(page_title="Large SQL Dump Explorer", layout="wide")

# Initialize session state for file path switching
if "active_sql_path" not in st.session_state:
    st.session_state.active_sql_path = ""
if "last_exported_path" not in st.session_state:
    st.session_state.last_exported_path = ""


@st.cache_data(show_spinner="Indexing SQL file & counting table rows...")
def index_sql_dump(file_path: str, file_mtime: float):
    """
    Streams the SQL dump line-by-line and records:
    - Byte offsets for CREATE TABLE, COPY ... FROM stdin, INSERT INTO, and ALTER TABLE / CREATE INDEX
    - Exact row counts per table without loading data into memory
    """
    tables = {}
    create_re = re.compile(
        r"^CREATE TABLE(?:\s+IF NOT EXISTS)?\s+([^\s(]+)", re.IGNORECASE
    )
    copy_re = re.compile(
        r"^COPY\s+([^\s(]+)\s*\(([^)]+)\)\s+FROM\s+stdin;", re.IGNORECASE
    )
    insert_re = re.compile(
        r"^INSERT INTO\s+([^\s(]+)", re.IGNORECASE
    )
    alter_re = re.compile(
        r"^ALTER TABLE(?:\s+ONLY)?\s+([^\s;]+)", re.IGNORECASE
    )
    index_re = re.compile(
        r"^CREATE(?:\s+UNIQUE)?\s+INDEX\s+[^\s]+\s+ON\s+([^\s(]+)", re.IGNORECASE
    )

    in_copy_table = None
    copy_row_counter = 0

    with open(file_path, "rb") as f:
        while True:
            offset = f.tell()
            raw_line = f.readline()
            if not raw_line:
                break

            # Fast path when counting rows inside a COPY block
            if in_copy_table is not None:
                stripped = raw_line.rstrip(b"\r\n")
                if stripped == b"\\.":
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

            # 1. Detect CREATE TABLE
            if upper_line.startswith("CREATE TABLE"):
                match = create_re.match(line)
                if match:
                    t_name = match.group(1).replace('"', "")
                    tables.setdefault(t_name, {"row_count": 0})["create_offset"] = offset

            # 2. Detect COPY ... FROM stdin; (standard pg_dump format)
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

            # 3. Detect INSERT INTO (if dump used --inserts)
            elif upper_line.startswith("INSERT INTO"):
                match = insert_re.match(line)
                if match:
                    t_name = match.group(1).replace('"', "")
                    entry = tables.setdefault(t_name, {"row_count": 0})
                    if "insert_offset" not in entry:
                        entry["insert_offset"] = offset
                    entry["row_count"] = entry.get("row_count", 0) + 1

            # 4. Track ALTER TABLE (primary keys, foreign keys, defaults)
            elif upper_line.startswith("ALTER TABLE"):
                match = alter_re.match(line)
                if match:
                    t_name = match.group(1).replace('"', "")
                    tables.setdefault(t_name, {"row_count": 0}).setdefault(
                        "post_offsets", []
                    ).append(offset)

            # 5. Track CREATE INDEX
            elif upper_line.startswith("CREATE INDEX") or upper_line.startswith("CREATE UNIQUE INDEX"):
                match = index_re.match(line)
                if match:
                    t_name = match.group(1).replace('"', "")
                    tables.setdefault(t_name, {"row_count": 0}).setdefault(
                        "post_offsets", []
                    ).append(offset)

    return tables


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


def export_single_table_to_sql(
    src_path: str,
    table_name: str,
    meta: dict,
    out_path: str,
    include_constraints: bool = True,
) -> tuple[int, float]:
    """
    Streams a single table's schema, data (COPY or INSERT), and optional constraints/indexes
    from `src_path` directly into `out_path` without loading the table into RAM.
    Returns (exported_row_count, output_size_mb).
    """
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

        # 1. Write CREATE TABLE
        if "create_offset" in meta:
            dst.write(b"-- Table Definition\n")
            src.seek(meta["create_offset"])
            for raw_line in src:
                dst.write(raw_line)
                if raw_line.decode("utf-8", errors="replace").strip().endswith(";"):
                    break
            dst.write(b"\n")

        # 2. Stream COPY block (if present)
        if "copy_header_offset" in meta:
            dst.write(b"-- Table Data (COPY format)\n")
            src.seek(meta["copy_header_offset"])
            # Write the COPY ... FROM stdin; header line
            copy_header = src.readline()
            dst.write(copy_header)
            # Stream rows until \.
            for raw_line in src:
                dst.write(raw_line)
                if raw_line.rstrip(b"\r\n") == b"\\.":
                    break
                exported_rows += 1
            dst.write(b"\n")

        # 3. Stream INSERT statements (if dump used INSERT instead of COPY)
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

        # 4. Write Primary Keys, Constraints, and Indexes
        if include_constraints and meta.get("post_offsets"):
            dst.write(b"-- Constraints & Indexes\n")
            for p_offset in meta["post_offsets"]:
                src.seek(p_offset)
                for raw_line in src:
                    dst.write(raw_line)
                    if raw_line.decode("utf-8", errors="replace").strip().endswith(";"):
                        break
                dst.write(b"\n")

    out_size_mb = os.path.getsize(out_path) / (1024**2)
    return exported_rows, out_size_mb

EXCEL_MAX_ROWS = 1_048_575  # Excel sheet limit (1,048,576 rows minus 1 header row)


def export_single_table_to_excel(
    src_path: str,
    table_name: str,
    meta: dict,
    out_path: str,
    max_rows: int = EXCEL_MAX_ROWS,
) -> tuple[int, float]:
    """
    Streams rows from a COPY block (or INSERT statements) into an Excel (.xlsx) file
    using openpyxl write_only mode for low RAM usage.
    Returns (exported_row_count, output_size_mb).
    """
    from openpyxl import Workbook

    wb = Workbook(write_only=True)
    ws = wb.create_sheet(title=table_name.split(".")[-1][:31])  # Excel tab max length is 31 chars

    columns = meta.get("columns", [])
    if columns:
        ws.append(columns)

    exported_rows = 0

    with open(src_path, "rb") as src:
        # 1. Stream COPY block (standard pg_dump format)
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

        # 2. Fallback: parse simple INSERT INTO ... VALUES (...) lines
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
    out_size_mb = os.path.getsize(out_path) / (1024**2)
    return exported_rows, out_size_mb

# --- UI Layout ---
st.title("🐘 Large PostgreSQL `.sql` Dump Explorer")
st.caption("Streams multi-gigabyte SQL dumps from disk, counts rows per table, and exports standalone table `.sql` files.")

with st.sidebar:
    st.header("1. Load `.sql` File")
    user_input_path = st.text_input(
        "Full path to `.sql` file:",
        value=st.session_state.active_sql_path,
        placeholder=r"C:\dumps\my_database.sql",
    ).strip().strip('"')

    if user_input_path != st.session_state.active_sql_path:
        st.session_state.active_sql_path = user_input_path
        st.session_state.last_exported_path = ""

    file_path = st.session_state.active_sql_path
    preview_rows = st.slider("Sample rows to preview:", min_value=10, max_value=500, value=50, step=10)

if not file_path:
    st.info("👈 Paste the full path to your `.sql` file in the sidebar to inspect its tables and row counts.")
    st.stop()

if not os.path.isfile(file_path):
    st.error(f"File not found: `{file_path}`")
    st.stop()

file_size_bytes = os.path.getsize(file_path)
file_size_label = (
    f"{file_size_bytes / (1024**3):.2f} GB"
    if file_size_bytes >= 1024**3
    else f"{file_size_bytes / (1024**2):.2f} MB"
)
file_mtime = os.path.getmtime(file_path)

tables = index_sql_dump(file_path, file_mtime)

if not tables:
    st.warning("No `CREATE TABLE` statements were found. Ensure this is a plain-text `.sql` dump.")
    st.stop()

total_db_rows = sum(t.get("row_count", 0) for t in tables.values())

with st.sidebar:
    st.success(
        f"**File:** `{os.path.basename(file_path)}` ({file_size_label})\n\n"
        f"**Tables:** {len(tables):,} | **Total Rows:** {total_db_rows:,}"
    )
    st.header("2. Select a Table")
    search_query = st.text_input("Filter table names:", placeholder="e.g., users, orders...")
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
    col_count = len(meta.get("columns", []))

    # Top Summary Metrics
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
            f"Only the first **{min(preview_rows, row_count):,} rows** are shown below to keep the UI fast."
        )

    tab_data, tab_schema, tab_export = st.tabs(
        ["📊 Data Preview", "🏗️ Table Schema (DDL)", "💾 Export Table "]
    )

    with tab_data:
        if "copy_data_offset" in meta:
            df = read_copy_sample(
                file_path,
                meta["copy_data_offset"],
                meta.get("columns", []),
                preview_rows,
            )
            if df.empty:
                st.info("This table exists in the dump, but it has 0 rows.")
            else:
                st.write(f"Showing **{len(df):,}** of **{row_count:,}** total rows:")
                st.dataframe(df, width="stretch")
        elif "insert_offset" in meta:
            st.info(f"This dump uses `INSERT INTO` statements ({row_count:,} total rows). Showing sample lines:")
            inserts = read_insert_sample(file_path, meta["insert_offset"], preview_rows)
            st.code("\n".join(inserts), language="sql")
        else:
            st.info("No data block (`COPY` or `INSERT`) was found for this table (schema-only table).")

    with tab_schema:
        if "create_offset" in meta:
            ddl = read_statement_block(file_path, meta["create_offset"])
            st.code(ddl, language="sql")
        else:
            st.warning("`CREATE TABLE` statement not found for this entry.")

    with tab_export:
        export_format = st.radio(
            "Select export format:",
            ["PostgreSQL (.sql)", "Excel (.xlsx)"],
            horizontal=True,
            key=f"fmt_{selected_table}",
        )

        default_dir = os.path.dirname(file_path)
        base_filename = selected_table.replace(".", "_")

        if export_format == "PostgreSQL (.sql)":
            st.markdown(
                f"Extract **`{selected_table}`** (**{row_count:,} rows**) into a standalone `.sql` file "
                f"by streaming directly from disk."
            )
            default_out_path = os.path.join(default_dir, f"{base_filename}.sql")
            out_path = st.text_input(
                "Output `.sql` file path:",
                value=default_out_path,
                key=f"export_sql_path_{selected_table}",
            ).strip().strip('"')

            include_constraints = st.checkbox(
                "Include Primary Keys, Foreign Keys, and Indexes (`ALTER TABLE` / `CREATE INDEX`)",
                value=True,
                key=f"constraints_{selected_table}",
            )

            if st.button("🚀 Export Table to `.sql` File", type="primary"):
                if os.path.abspath(out_path) == os.path.abspath(file_path):
                    st.error("Output path cannot overwrite the source `.sql` file.")
                else:
                    with st.spinner(f"Streaming {row_count:,} rows to `{os.path.basename(out_path)}`..."):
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

        else:  # Excel (.xlsx)
            if row_count > EXCEL_MAX_ROWS:
                st.warning(
                    f"⚠️ Excel supports a maximum of **{EXCEL_MAX_ROWS:,} data rows** per sheet. "
                    f"This table has **{row_count:,} rows**, so only the first **{EXCEL_MAX_ROWS:,}** rows will be exported."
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
                    )
                st.session_state.last_exported_path = xlsx_out_path
                st.success(
                    f"✅ Exported **`{selected_table}`** ({exported_count:,} rows, **{size_mb:.2f} MB**) "
                    f"to:\n`{xlsx_out_path}`"
                )

        # Post-export actions (Open .sql in UI or Download .sql / .xlsx)
        if st.session_state.last_exported_path and os.path.isfile(st.session_state.last_exported_path):
            st.divider()
            exported_file = st.session_state.last_exported_path
            is_sql = exported_file.lower().endswith(".sql")
            st.write(f"**Ready:** `{exported_file}`")

            col_open, col_dl = st.columns(2)
            if is_sql:
                with col_open:
                    if st.button("🔍 Open Exported `.sql` File in This UI"):
                        st.session_state.active_sql_path = exported_file
                        st.session_state.last_exported_path = ""
                        st.rerun()

            with col_dl:
                if os.path.getsize(exported_file) < 200 * 1024**2:
                    mime_type = (
                        "application/sql"
                        if is_sql
                        else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
                    )
                    with open(exported_file, "rb") as f_dl:
                        st.download_button(
                            label=f"⬇️ Download {os.path.basename(exported_file)}",
                            data=f_dl,
                            file_name=os.path.basename(exported_file),
                            mime=mime_type,
                        )