#!/usr/bin/env python3
"""Batched low-RAM image decryption + Apple Vision OCR + Drive upload for WeChat msg/attach."""
from __future__ import annotations

from . import paths

import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import time
from typing import Dict, List, Tuple

from wechat_mcp.config import load_config
from wechat_mcp.db.media_crypto import decode_dat_bytes, parse_image_format_and_dimensions
from wechat_mcp.db.multimodal_index import VisionOCRBackend

TZ_SH = timezone(timedelta(hours=8))
CACHE_DB = paths.CACHE_DB
DEFAULT_SYNC_CFG = paths.DEFAULT_CONFIG_PATH
RCLONE_BIN = paths.RCLONE_BIN
TMP_BATCH_DIR = paths.TMP_ROOT / "wechat_memory_img_batch"
_YM_RE = re.compile(r"^\d{4}-\d{2}$")

_FMT_EXT = {
    "JPEG": ".jpg",
    "PNG": ".png",
    "GIF": ".gif",
    "WEBP": ".webp",
    "BMP": ".bmp",
    "TIFF": ".tiff",
}


def init_cache_conn(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL;")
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
    conn.commit()
    return conn


def collect_full_dat_images(attach_dir: Path) -> List[Tuple[str, Path, str]]:
    """Return deduplicated list of (img_key, path, yyyy_mm) for all full-res .dat images."""
    by_key: Dict[str, Tuple[int, Path, str]] = {}
    for p in attach_dir.rglob("*.dat"):
        if not p.is_file() or p.is_symlink():
            continue
        n = p.name
        if n.endswith("_t.dat") or "_t." in n:
            continue
        img_key = p.stem.lower().split("_")[0]
        if len(img_key) < 16:
            continue
        try:
            st = p.stat()
            sz = st.st_size
        except OSError:
            continue
        if sz <= 0:
            continue
        ym = "unknown"
        for part in p.parts:
            if _YM_RE.fullmatch(part):
                ym = part
                break
        if ym == "unknown":
            ym = datetime.fromtimestamp(st.st_mtime, tz=TZ_SH).strftime("%Y-%m")
        prev = by_key.get(img_key)
        if prev is None or sz > prev[0]:
            by_key[img_key] = (sz, p, ym)

    items = [(k, v[1], v[2]) for k, v in by_key.items()]
    items.sort(key=lambda x: x[2], reverse=True)
    return items


def main() -> int:
    parser = argparse.ArgumentParser(description="Batch decrypt, Vision-OCR, and upload WeChat full-res images.")
    parser.add_argument("--batch-size", type=int, default=200)
    parser.add_argument("--no-upload", action="store_true")
    parser.add_argument("--limit", type=int, default=0)
    args = parser.parse_args()

    mcp_cfg = load_config()
    sync_cfg = json.loads(DEFAULT_SYNC_CFG.read_text(encoding="utf-8"))
    keys_data = json.loads(mcp_cfg.keys_file.read_text(encoding="utf-8"))
    aes_key = keys_data.get("_image_aes_key")
    xor_key = keys_data.get("_image_xor_key")
    if isinstance(xor_key, str):
        xor_key = int(xor_key, 16) if xor_key.startswith("0x") else int(xor_key)

    attach_dir = mcp_cfg.wechat_base_dir / "msg" / "attach"
    all_imgs = collect_full_dat_images(attach_dir)

    conn = init_cache_conn(CACHE_DB)
    existing = {r[0] for r in conn.execute("SELECT img_key FROM image_ocr").fetchall()}
    todo = [item for item in all_imgs if item[0] not in existing]
    if args.limit > 0:
        todo = todo[: args.limit]

    print(f"IMAGES_PLAN total_full={len(all_imgs)} already_cached={len(existing)} todo={len(todo)}", flush=True)
    if not todo:
        conn.close()
        return 0

    ocr = VisionOCRBackend(batch_size=25, timeout_seconds=90)
    remote = paths.resolve_rclone_target(str(sync_cfg["rclone_remote"]), "media/images", ensure_local_dir=True)

    done = 0
    ocr_nonempty = 0
    decode_err = 0
    bs = max(1, args.batch_size)

    for start in range(0, len(todo), bs):
        batch = todo[start : start + bs]
        if TMP_BATCH_DIR.exists():
            shutil.rmtree(TMP_BATCH_DIR)
        TMP_BATCH_DIR.mkdir(parents=True, exist_ok=True)
        os.chmod(TMP_BATCH_DIR, 0o700)

        decoded_records: List[Tuple[str, Path, int, int, str]] = []
        for img_key, dat_path, ym in batch:
            try:
                raw = dat_path.read_bytes()
                plain, _container = decode_dat_bytes(raw, aes_key=aes_key, xor_key=xor_key)
                fmt, w, h = parse_image_format_and_dimensions(plain)
                ext = _FMT_EXT.get(fmt.upper(), ".jpg")
                ym_dir = TMP_BATCH_DIR / ym
                ym_dir.mkdir(parents=True, exist_ok=True)
                out_file = ym_dir / f"{img_key}{ext}"
                out_file.write_bytes(plain)
                decoded_records.append((img_key, out_file, w, h, f"media/images/{ym}/{img_key}{ext}"))
            except Exception:
                decode_err += 1
                conn.execute(
                    "INSERT OR REPLACE INTO image_ocr (img_key, text, width, height, drive_rel_path, updated_at) VALUES (?, '', 0, 0, '', ?)",
                    (img_key, int(time.time())),
                )

        ocr_map = ocr.extract_batch([rec[1] for rec in decoded_records]) if decoded_records else {}
        now_ts = int(time.time())

        if not args.no_upload and decoded_records:
            subprocess.run(
                [RCLONE_BIN, "copy", str(TMP_BATCH_DIR), remote, "--transfers", "4", "--checkers", "4"],
                check=True,
                capture_output=True,
                text=True,
            )

        for img_key, out_file, w, h, rel in decoded_records:
            txt = re.sub(r"\s+", " ", ocr_map.get(str(out_file), "") or "").strip()
            if txt:
                ocr_nonempty += 1
            conn.execute(
                "INSERT OR REPLACE INTO image_ocr (img_key, text, width, height, drive_rel_path, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                (img_key, txt, w, h, rel, now_ts),
            )
        conn.commit()
        shutil.rmtree(TMP_BATCH_DIR, ignore_errors=True)
        done += len(batch)
        print(f"IMG_BATCH done={done}/{len(todo)} ocr_nonempty={ocr_nonempty} decode_err={decode_err}", flush=True)

    conn.close()
    print(f"IMAGES_DONE processed={done} ocr_nonempty={ocr_nonempty} decode_err={decode_err}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
