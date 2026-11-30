"""
Standalone Resume-to-PDF Converter (separate from the runtime app pipeline).
Converts .docx, .doc, and .txt files in backend/applicants_resumes/ into clean A4 PDFs
using PyMuPDF (fitz.Story) + python-docx so every candidate has a native PDF preview.

Usage:
  python scripts/convert_resumes_to_pdf.py
  python scripts/convert_resumes_to_pdf.py --archive-originals
"""

import os
import sys
import html
import shutil
import argparse

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BACKEND_DIR)

import pymupdf as fitz
import docx
from ingest_resumes import extract_text_from_doc


def read_docx_paragraphs(filepath: str) -> list[str]:
    import zipfile
    import xml.etree.ElementTree as ET

    with open(filepath, "rb") as f:
        header = f.read(8)

    # Misnamed legacy OLE2 .doc saved as .docx
    if header.startswith(b"\xd0\xcf\x11\xe0"):
        text = extract_text_from_doc(filepath)
        return [line.strip() for line in text.splitlines() if line.strip()]

    # Misnamed plain-text/HTML saved as .docx
    if not zipfile.is_zipfile(filepath):
        with open(filepath, "r", encoding="utf-8", errors="ignore") as f:
            return [line.strip() for line in f.read().splitlines() if line.strip()]

    lines = []
    try:
        doc = docx.Document(filepath)
        lines = [p.text.strip() for p in doc.paragraphs if p.text and p.text.strip()]
        for table in doc.tables:
            for row in table.rows:
                cells = [c.text.strip() for c in row.cells if c.text and c.text.strip()]
                if cells:
                    lines.append(" | ".join(cells))
    except Exception:
        lines = []

    # Fallback: extract all <w:t> nodes (catches textboxes/shapes)
    if not lines:
        with zipfile.ZipFile(filepath) as z:
            if "word/document.xml" in z.namelist():
                root = ET.fromstring(z.read("word/document.xml"))
                for p in root.iter("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}p"):
                    txt = "".join(t.text or "" for t in p.iter("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}t")).strip()
                    if txt:
                        lines.append(txt)
    return lines


def read_resume_lines(filepath: str) -> list[str]:
    ext = os.path.splitext(filepath)[1].lower()
    if ext == ".docx":
        return read_docx_paragraphs(filepath)
    if ext == ".doc":
        text = extract_text_from_doc(filepath)
        return [line.strip() for line in text.splitlines() if line.strip()]
    if ext == ".txt":
        with open(filepath, "r", encoding="utf-8", errors="ignore") as f:
            return [line.strip() for line in f.read().splitlines() if line.strip()]
    return []


def lines_to_pdf(lines: list[str], out_pdf_path: str) -> None:
    body_parts = []
    for i, line in enumerate(lines):
        escaped = html.escape(line)
        if i == 0 and len(line) < 80:
            body_parts.append(f"<h2>{escaped}</h2>")
        else:
            body_parts.append(f"<p>{escaped}</p>")

    html_doc = f"""
    <html>
      <head>
        <style>
          body {{ font-family: sans-serif; font-size: 10.5pt; line-height: 1.4; color: #1e293b; }}
          h2 {{ font-size: 14pt; margin: 0 0 8pt 0; color: #0f172a; }}
          p {{ margin: 0 0 5pt 0; }}
        </style>
      </head>
      <body>{"".join(body_parts)}</body>
    </html>
    """

    story = fitz.Story(html=html_doc)
    writer = fitz.DocumentWriter(out_pdf_path)
    mediabox = fitz.paper_rect("a4")
    where = mediabox + (36, 36, -36, -36)  # 0.5-inch margins

    more = True
    while more:
        dev = writer.begin_page(mediabox)
        more, _ = story.place(where)
        story.draw(dev, None)
        writer.end_page()
    writer.close()


def convert_all(archive_originals: bool = False) -> None:
    resumes_dir = os.path.join(BACKEND_DIR, "applicants_resumes")
    archive_dir = os.path.join(BACKEND_DIR, "applicants_resumes_originals")

    files = sorted(
        f for f in os.listdir(resumes_dir)
        if f.lower().endswith((".docx", ".doc", ".txt"))
    )
    print(f"Found {len(files)} non-PDF resumes to convert in {resumes_dir}")

    converted = 0
    skipped = 0
    failed = 0

    for fname in files:
        src = os.path.join(resumes_dir, fname)
        stem = os.path.splitext(fname)[0]
        dst = os.path.join(resumes_dir, f"{stem}.pdf")

        if os.path.exists(dst):
            skipped += 1
            if archive_originals:
                os.makedirs(archive_dir, exist_ok=True)
                shutil.move(src, os.path.join(archive_dir, fname))
            continue

        try:
            lines = read_resume_lines(src)
            if not lines:
                print(f"  [SKIP] Empty text: {fname}")
                failed += 1
                continue
            lines_to_pdf(lines, dst)
            converted += 1
            print(f"  [OK] {fname} -> {stem}.pdf ({len(lines)} lines)")
            if archive_originals:
                os.makedirs(archive_dir, exist_ok=True)
                shutil.move(src, os.path.join(archive_dir, fname))
        except Exception as e:
            failed += 1
            print(f"  [ERR] {fname}: {e}")

    print(f"\nDone! Converted: {converted} | Already PDF: {skipped} | Failed/Empty: {failed}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Convert .doc/.docx/.txt resumes to PDF")
    parser.add_argument(
        "--archive-originals",
        action="store_true",
        help="Move converted .doc/.docx/.txt files to backend/applicants_resumes_originals/",
    )
    args = parser.parse_args()
    convert_all(archive_originals=args.archive_originals)
