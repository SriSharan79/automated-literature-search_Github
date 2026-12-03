import re
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urljoin, urlparse

import openpyxl
import requests
from bs4 import BeautifulSoup

# --- CONFIGURATION ---
INDEX_URL = "https://www.icas.org/icas_archive/icas2024/data/alle.htm"
OUTPUT_DIR = Path(r"C:\Users\kata_du\Documents\ICAS2024")  # Change to your desired folder
LOG_FILE = OUTPUT_DIR / "download_log.xlsx"
DELAY_SECONDS = 0.5

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Referer": "https://www.icas.org/",
}


def decode_html(raw_bytes: bytes) -> str:
    """Handles UTF-16 BOM (ÿþ) or falls back to UTF-8/Latin-1."""
    if raw_bytes.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw_bytes.decode("utf-16")
    try:
        return raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return raw_bytes.decode("latin-1", errors="replace")


def init_excel_log(log_path: Path):
    """Creates the Excel log if missing, or loads it to resume progress."""
    if log_path.exists():
        wb = openpyxl.load_workbook(log_path)
        ws = wb.active
    else:
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Download Log"
        ws.append(["Paper ID / Title", "Preview URL", "PDF URL", "Saved Filename", "Status", "Timestamp"])
        wb.save(log_path)
    return wb, ws


def get_preview_links(session: requests.Session, index_url: str) -> list[tuple[str, str]]:
    """Extracts all preview page URLs and titles from alle.htm."""
    resp = session.get(index_url, timeout=30)
    resp.raise_for_status()
    html = decode_html(resp.content)
    soup = BeautifulSoup(html, "html.parser")

    links = []
    seen_urls = set()

    for a_tag in soup.find_all("a", href=True):
        href = a_tag["href"].strip()
        if any(ext in href.lower() for ext in ("preview/", ".htm", ".pdf")):
            full_url = urljoin(index_url, href)
            if full_url != index_url and full_url not in seen_urls:
                seen_urls.add(full_url)
                label = a_tag.get_text(" ", strip=True) or Path(urlparse(full_url).path).stem
                links.append((label, full_url))

    return links


def find_pdf_url(session: requests.Session, page_url: str) -> str | None:
    """Finds the PDF download link inside a preview page."""
    if page_url.lower().endswith(".pdf"):
        return page_url

    resp = session.get(page_url, timeout=30)
    resp.raise_for_status()
    html = decode_html(resp.content)
    soup = BeautifulSoup(html, "html.parser")

    # 1. Standard <a href="...pdf">
    for a_tag in soup.find_all("a", href=True):
        href = a_tag["href"].strip()
        if ".pdf" in href.lower():
            return urljoin(page_url, href)

    # 2. <iframe src="...pdf"> or <embed src="...pdf">
    for tag in soup.find_all(["iframe", "embed"], src=True):
        src = tag["src"].strip()
        if ".pdf" in src.lower():
            return urljoin(page_url, src)

    # 3. JavaScript onclick / window.open references to a .pdf
    pdf_match = re.search(r"""['"]([^'"]+\.pdf)['"]""", html, re.IGNORECASE)
    if pdf_match:
        return urljoin(page_url, pdf_match.group(1))

    return None


def download_pdf(session: requests.Session, pdf_url: str, dest_path: Path) -> None:
    """Streams and saves the PDF file to disk."""
    with session.get(pdf_url, stream=True, timeout=60) as resp:
        resp.raise_for_status()
        with open(dest_path, "wb") as f:
            for chunk in resp.iter_content(chunk_size=8192):
                if chunk:
                    f.write(chunk)


def main():
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    wb, ws = init_excel_log(LOG_FILE)

    session = requests.Session()
    session.headers.update(HEADERS)

    print(f"Fetching paper list from {INDEX_URL}...")
    preview_links = get_preview_links(session, INDEX_URL)
    total = len(preview_links)
    print(f"Found {total} links.\n")

    for idx, (title, preview_url) in enumerate(preview_links, start=1):
        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        try:
            pdf_url = find_pdf_url(session, preview_url)
            if not pdf_url:
                status = "PDF link not found"
                print(f"[{idx}/{total}] SKIP ({status}): {preview_url}")
                ws.append([title, preview_url, "", "", status, timestamp])
                wb.save(LOG_FILE)
                continue

            filename = Path(urlparse(pdf_url).path).name
            if not filename.lower().endswith(".pdf"):
                filename = f"{Path(urlparse(preview_url).path).stem}.pdf"

            dest_path = OUTPUT_DIR / filename

            if dest_path.exists() and dest_path.stat().st_size > 0:
                status = "Skipped (Already Exists)"
                print(f"[{idx}/{total}] EXISTS: {filename}")
            else:
                download_pdf(session, pdf_url, dest_path)
                status = "Downloaded"
                print(f"[{idx}/{total}] OK: {filename}")

            ws.append([title, preview_url, pdf_url, filename, status, timestamp])

        except Exception as exc:
            status = f"Error: {exc}"
            print(f"[{idx}/{total}] FAILED: {preview_url} -> {exc}")
            ws.append([title, preview_url, "", "", status, timestamp])

        wb.save(LOG_FILE)
        time.sleep(DELAY_SECONDS)

    print(f"\nDone. Saved to: {OUTPUT_DIR}")


if __name__ == "__main__":
    main()