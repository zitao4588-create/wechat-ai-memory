#!/usr/bin/env python3
"""Pack historical decrypted WeChat SILK v3 voices from media_*.db into a compact SQLite pack for Colab GPU."""
from __future__ import annotations

import argparse
from pathlib import Path
import sqlite3
import tempfile

from wechat_mcp.config import load_config


def main() -> int:
    ap = argparse.ArgumentParser(description="Pack uncached SILK v3 voice blobs for one-time Colab batch transcription.")
    ap.add_argument("--cache-db", type=Path, default=Path("~/.local/share/wechat-ai-memory/enrichment_cache.sqlite").expanduser())
    ap.add_argument("--out", type=Path, default=Path(tempfile.gettempdir()) / "wechat_voices_pack.sqlite")
    args = ap.parse_args()

    mcp_cfg = load_config()
    msg_dir = mcp_cfg.decrypted_dir / "message"
    media_dbs = sorted(p for p in msg_dir.glob("media_*.db") if p.is_file() and not p.is_symlink())

    cached_ids: set[int] = set()
    if args.cache_db.is_file():
        cc = sqlite3.connect(f"{args.cache_db.resolve().as_uri()}?mode=ro", uri=True)
        try:
            cached_ids = {int(r[0]) for r in cc.execute("SELECT svr_id FROM voice_transcripts").fetchall()}
        except sqlite3.Error:
            cached_ids = set()
        finally:
            cc.close()

    if args.out.exists():
        args.out.unlink()
    args.out.parent.mkdir(parents=True, exist_ok=True)
    out_conn = sqlite3.connect(str(args.out))
    out_conn.execute(
        "CREATE TABLE voices (idx INTEGER PRIMARY KEY AUTOINCREMENT, svr_id INTEGER UNIQUE, codec TEXT, payload BLOB)"
    )

    packed = 0
    skipped_cached = 0
    skipped_other = 0
    seen: set[int] = set()
    for dbp in media_dbs:
        conn = sqlite3.connect(f"{dbp.resolve().as_uri()}?mode=ro", uri=True)
        try:
            for sid_raw, blob in conn.execute("SELECT svr_id, voice_data FROM VoiceInfo WHERE voice_data IS NOT NULL"):
                if sid_raw is None or not blob:
                    skipped_other += 1
                    continue
                sid = int(sid_raw)
                if sid in seen:
                    continue
                seen.add(sid)
                if sid in cached_ids:
                    skipped_cached += 1
                    continue
                b = bytes(blob)
                if b.startswith((b"\x02#!SILK_V3", b"#!SILK_V3")):
                    out_conn.execute("INSERT INTO voices (svr_id, codec, payload) VALUES (?, 'silk', ?)", (sid, b))
                    packed += 1
                else:
                    skipped_other += 1
        finally:
            conn.close()

    out_conn.commit()
    out_conn.close()
    sz_mb = round(args.out.stat().st_size / (1024 * 1024), 2) if args.out.is_file() else 0.0
    print(f"VOICE_PACK_OK packed={packed} skipped_cached={skipped_cached} skipped_other={skipped_other} size_mb={sz_mb} out={args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
