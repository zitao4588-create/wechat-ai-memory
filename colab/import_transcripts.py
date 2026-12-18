#!/usr/bin/env python3
"""Import Colab voice_transcripts.jsonl into enrichment_cache.sqlite."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sqlite3
import time


def main() -> int:
    ap = argparse.ArgumentParser(description="Upsert Colab JSONL voice transcripts into enrichment_cache.sqlite.")
    ap.add_argument("--jsonl", type=Path, required=True)
    ap.add_argument("--cache-db", type=Path, default=Path("~/.local/share/wechat-ai-memory/enrichment_cache.sqlite").expanduser())
    ap.add_argument("--model", default="faster-whisper-large-v3-turbo")
    args = ap.parse_args()

    args.cache_db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(args.cache_db), timeout=60)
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

    now_ts = int(time.time())
    batch = []
    tot = 0
    with args.jsonl.open("r", encoding="utf-8") as fh:
        for line in fh:
            if not line.strip():
                continue
            rec = json.loads(line)
            batch.append((int(rec["svr_id"]), str(rec.get("text") or ""), float(rec.get("dur") or 0.0), args.model, now_ts))
            if len(batch) >= 2000:
                conn.executemany(
                    "INSERT OR REPLACE INTO voice_transcripts (svr_id, text, duration_sec, model, updated_at) VALUES (?, ?, ?, ?, ?)",
                    batch,
                )
                conn.commit()
                tot += len(batch)
                batch.clear()
    if batch:
        conn.executemany(
            "INSERT OR REPLACE INTO voice_transcripts (svr_id, text, duration_sec, model, updated_at) VALUES (?, ?, ?, ?, ?)",
            batch,
        )
        conn.commit()
        tot += len(batch)

    cnt, nonempty = conn.execute(
        "SELECT COUNT(*), SUM(CASE WHEN text != '' THEN 1 ELSE 0 END) FROM voice_transcripts"
    ).fetchone()
    conn.close()
    print(f"VOICE_DB_IMPORTED upserted={tot} total_rows={cnt} nonempty={nonempty}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
