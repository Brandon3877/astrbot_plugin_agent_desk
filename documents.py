"""Extract document text without running macros, resolving links or modifying originals."""

from __future__ import annotations

import io
import os
import subprocess
import sys
import zipfile
from pathlib import Path

MAX_INPUT = 12 * 1024 * 1024
MAX_OUTPUT = 2 * 1024 * 1024


def read(data, extension):
    # Fixed parser in an isolated interpreter, with no job paths or credentials.
    # Feed the document via stdin. A stalled parser must not stall the worker.
    if len(data) > MAX_INPUT or extension not in (".docx", ".xlsx", ".pdf"):
        raise ValueError
    proc = subprocess.run(
        [sys.executable, "-I", "-B", str(Path(__file__).resolve()), extension],
        input=data,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=10,
        env={k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR") if k in os.environ},
        check=True,
    )
    if not proc.stdout.strip() or len(proc.stdout) > MAX_OUTPUT:
        raise ValueError
    return proc.stdout.decode("utf-8")


def lines(data, suffix):
    if suffix == ".pdf":
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted or len(reader.pages) > 400:
            raise ValueError
        for i, page in enumerate(reader.pages, 1):
            text = page.extract_text()
            if text and text.strip():
                yield f"[p.{i}] {text}"
        return
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        if (
            len(z.infolist()) > 2048
            or sum(x.file_size for x in z.infolist()) > 32 * 1024 * 1024
        ):
            raise ValueError
        if suffix == ".docx":
            from defusedxml.ElementTree import fromstring

            ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
            for p in fromstring(z.read("word/document.xml"), forbid_dtd=True).iter(
                ns + "p"
            ):
                row = "".join(x.text or "" for x in p.iter(ns + "t"))
                if row.strip():
                    yield row
            return
    if suffix == ".xlsx":
        from openpyxl import load_workbook

        book = load_workbook(
            io.BytesIO(data), read_only=True, keep_links=False, data_only=False
        )
        try:
            for sheet in book.worksheets:
                if (sheet.max_row or 0) * (sheet.max_column or 0) > 500000:
                    raise ValueError
                for i, row in enumerate(sheet.iter_rows(values_only=True), 1):
                    line = "\t".join("" if x is None else str(x) for x in row).rstrip()
                    if line.strip():
                        yield f"[{sheet.title} {i}] {line}"
        finally:
            book.close()


if __name__ == "__main__":
    if sys.platform.startswith("linux"):
        import resource

        resource.setrlimit(resource.RLIMIT_AS, (768 * 1024**2, 768 * 1024**2))
        resource.setrlimit(resource.RLIMIT_CPU, (7, 8))
    total = 0
    raw = sys.stdin.buffer.read(MAX_INPUT + 1)
    if len(raw) > MAX_INPUT:
        raise ValueError
    for row in lines(raw, sys.argv[1]):
        buf = (row + "\n").encode("utf-8")
        total += len(buf)
        if total > MAX_OUTPUT:
            raise ValueError
        sys.stdout.buffer.write(buf)
