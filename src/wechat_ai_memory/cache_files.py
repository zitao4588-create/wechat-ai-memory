#!/usr/bin/env python3
"""Initialize enrichment_cache.sqlite and cache text excerpts for all local msg/file documents."""
from __future__ import annotations

from . import paths

import os
from pathlib import Path
import re
import sqlite3
import subprocess
import tempfile
import time
import xml.etree.ElementTree as ET
import zipfile

from wechat_mcp.config import load_config

CACHE_DB = paths.CACHE_DB
PYMUPDF_BIN = paths.PYMUPDF_BIN
TEXTUTIL_BIN = paths.TEXTUTIL_BIN


def init_cache_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(db_path.parent, 0o700)
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS voice_transcripts (
            svr_id INTEGER PRIMARY KEY,
            text TEXT NOT NULL,
            duration_sec REAL,
            model TEXT,
            updated_at INTEGER NOT NULL
        );
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS image_ocr (
            img_key TEXT PRIMARY KEY,
            text TEXT NOT NULL,
            width INTEGER,
            height INTEGER,
            drive_rel_path TEXT,
            updated_at INTEGER NOT NULL
        );
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS file_texts (
            file_name_norm TEXT PRIMARY KEY,
            file_name TEXT NOT NULL,
            drive_rel_path TEXT,
            file_size INTEGER,
            text_excerpt TEXT NOT NULL,
            updated_at INTEGER NOT NULL
        );
        """
    )
    conn.commit()
    os.chmod(db_path, 0o600)
    return conn


def extract_office_xml_text(path: Path, ext: str) -> str:
    texts: list[str] = []
    with zipfile.ZipFile(path, "r") as zf:
        names = zf.namelist()
        if ext == ".docx":
            targets = [n for n in ("word/document.xml", "word/header1.xml", "word/footer1.xml") if n in names]
        elif ext == ".pptx":
            targets = sorted(
                [n for n in names if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)],
                key=lambda x: int(re.search(r"(\d+)", x).group(1)),
            )
        elif ext == ".xlsx":
            targets = [n for n in ("xl/sharedStrings.xml",) if n in names]
            targets.extend(sorted(n for n in names if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", n))[:15])
        else:
            targets = []
        for t in targets:
            try:
                root = ET.fromstring(zf.read(t))
                if ext == ".xlsx" and "sheet" in t:
                    vals = [el.text.strip() for el in root.iter() if el.tag.endswith(("}v", "}t")) and el.text and el.text.strip()]
                    if vals:
                        texts.append(f"[{Path(t).stem}] " + " | ".join(vals[:200]))
                else:
                    vals = [el.text for el in root.iter() if el.text and el.text.strip()]
                    if vals:
                        texts.append(" ".join(vals))
            except Exception:
                continue
    return "\n".join(texts)


def extract_excerpt(path: Path, max_chars: int = 600) -> str:
    ext = path.suffix.lower()
    raw_txt = ""
    try:
        if ext == ".pdf":
            with tempfile.NamedTemporaryFile(suffix=".txt", delete=True) as tf:
                out_p = tf.name
            try:
                subprocess.run(
                    [PYMUPDF_BIN, "gettext", "-output", out_p, str(path)],
                    check=True,
                    capture_output=True,
                    timeout=15,
                )
                raw_txt = Path(out_p).read_text(encoding="utf-8", errors="replace")
            finally:
                if Path(out_p).exists():
                    Path(out_p).unlink()
        elif ext in (".docx", ".pptx", ".xlsx"):
            raw_txt = extract_office_xml_text(path, ext)
        elif ext in (".doc", ".rtf", ".html", ".htm"):
            p = subprocess.run(
                [TEXTUTIL_BIN, "-convert", "txt", "-stdout", str(path)],
                check=True,
                capture_output=True,
                timeout=15,
            )
            raw_txt = p.stdout.decode("utf-8", errors="replace")
        elif ext in (".txt", ".md", ".csv", ".json", ".log", ".xml", ".yaml", ".yml"):
            raw = path.read_bytes()[: max_chars * 8]
            for enc in ("utf-8", "gb18030", "utf-16"):
                try:
                    raw_txt = raw.decode(enc)
                    break
                except UnicodeDecodeError:
                    continue
        elif ext == ".zip":
            with zipfile.ZipFile(path, "r") as zf:
                names = zf.namelist()
            raw_txt = f"压缩包({len(names)}项): " + ", ".join(names[:20])
    except Exception:
        raw_txt = ""
    cleaned = re.sub(r"\s+", " ", raw_txt).strip()
    if len(cleaned) > max_chars:
        return cleaned[:max_chars] + "…"
    return cleaned


def main() -> int:
    mcp_cfg = load_config()
    msg_file_dir = mcp_cfg.wechat_base_dir / "msg" / "file"
    conn = init_cache_db(CACHE_DB)
    now_ts = int(time.time())
    count = 0
    with_text = 0
    if msg_file_dir.is_dir():
        files = sorted([p for p in msg_file_dir.rglob("*") if p.is_file()], key=lambda p: p.stat().st_mtime, reverse=True)
        for p in files:
            rel = p.relative_to(msg_file_dir).as_posix()
            sz = p.stat().st_size
            excerpt = extract_excerpt(p, max_chars=600)
            if excerpt:
                with_text += 1
            conn.execute(
                """
                INSERT INTO file_texts (file_name_norm, file_name, drive_rel_path, file_size, text_excerpt, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(file_name_norm) DO UPDATE SET
                    file_name=excluded.file_name,
                    drive_rel_path=excluded.drive_rel_path,
                    file_size=excluded.file_size,
                    text_excerpt=CASE WHEN length(excluded.text_excerpt) > 0 THEN excluded.text_excerpt ELSE file_texts.text_excerpt END,
                    updated_at=excluded.updated_at;
                """,
                (p.name.strip().casefold(), p.name, f"media/files/{rel}", sz, excerpt, now_ts),
            )
            count += 1
        conn.commit()
    total_rows = conn.execute("SELECT COUNT(*) FROM file_texts").fetchone()[0]
    conn.close()
    print(f"FILE_CACHE_OK scanned={count} with_text={with_text} total_db_rows={total_rows}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
