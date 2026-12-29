#!/usr/bin/env python3
"""Daily overnight (03:30) incremental updater + Sunday full refresh for WeChat archive & media."""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import shutil
import subprocess
import sys
import time
from typing import Any, Dict

from wechat_mcp.config import load_config
from wechat_mcp.crypto.sync import SyncManager

from . import paths

TZ_SH = timezone(timedelta(hours=8))


def run_step(cmd: list[str], *, timeout: int = 1800) -> Dict[str, Any]:
    t0 = time.monotonic()
    res = subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=timeout)
    out = (res.stdout or "").strip().splitlines()
    return {
        "cmd": " ".join(cmd),
        "elapsed_sec": round(time.monotonic() - t0, 2),
        "tail": out[-1] if out else "",
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Daily incremental WeChat history & media archive updater.")
    ap.add_argument("--config", type=Path, default=paths.DEFAULT_CONFIG_PATH)
    ap.add_argument("--full", action="store_true", help="Force full dual-view & deep-enrich rebuild")
    ap.add_argument("--dry-run", action="store_true", help="Run local DB/OCR/ASR steps without uploading")
    args = ap.parse_args()

    t_start = time.monotonic()
    now_dt = datetime.now(tz=TZ_SH)
    is_full = bool(args.full or now_dt.weekday() == 6)

    sync_cfg = json.loads(args.config.read_text(encoding="utf-8"))
    mcp_cfg = load_config()
    raw_remote = str(sync_cfg["rclone_remote"])
    tmp_unified = paths.DATA_DIR / "tmp_unified"
    tmp_enrich = paths.DATA_DIR / "tmp_enrich"
    report: Dict[str, Any] = {
        "started_at": now_dt.isoformat(),
        "mode": "dry_run" if args.dry_run else ("full" if is_full else "incremental"),
        "steps": {},
    }

    t0 = time.monotonic()
    SyncManager(mcp_cfg).sync_all()
    report["steps"]["db_sync"] = {"elapsed_sec": round(time.monotonic() - t0, 2)}

    report["steps"]["voices"] = run_step(
        [sys.executable, "-m", "wechat_ai_memory.transcribe_voices", "--since-days", "7", "--limit", "50"],
        timeout=600,
    )

    ocr_cmd = [sys.executable, "-m", "wechat_ai_memory.ocr_images", "--batch-size", "50"]
    if args.dry_run:
        ocr_cmd.append("--no-upload")
    report["steps"]["images_ocr"] = run_step(ocr_cmd, timeout=1800)

    report["steps"]["file_cache"] = run_step(
        [sys.executable, "-m", "wechat_ai_memory.cache_files"],
        timeout=600,
    )

    if not args.dry_run:
        for sub, dst in (("file", "media/files"), ("video", "media/videos")):
            src_dir = mcp_cfg.wechat_base_dir / "msg" / sub
            if src_dir.is_dir():
                target_dst = paths.resolve_rclone_target(raw_remote, dst, ensure_local_dir=True)
                report["steps"][f"media_{sub}"] = run_step(
                    [paths.RCLONE_BIN, "copy", str(src_dir), target_dst, "--transfers", "2", "--checkers", "4"],
                    timeout=1800,
                )

    unified_cmd = [sys.executable, "-m", "wechat_ai_memory.unified_export", "--config", str(args.config)]
    if not is_full:
        unified_cmd.extend(["--incremental-days", "7"])
    if not args.dry_run:
        unified_cmd.append("--upload")
    try:
        report["steps"]["unified_export"] = run_step(unified_cmd, timeout=1800)
    finally:
        if not args.dry_run:
            shutil.rmtree(tmp_unified, ignore_errors=True)

    if is_full:
        enrich_cmd = [sys.executable, "-m", "wechat_ai_memory.deep_enrich", "--config", str(args.config)]
        if not args.dry_run:
            enrich_cmd.append("--upload")
        try:
            report["steps"]["deep_enrich"] = run_step(enrich_cmd, timeout=1800)
        finally:
            if not args.dry_run:
                shutil.rmtree(tmp_enrich, ignore_errors=True)

    report["total_elapsed_sec"] = round(time.monotonic() - t_start, 2)
    print(json.dumps(report, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
