#!/usr/bin/env python3
"""On-demand transient local SILK/OPUS WeChat voice transcriber via whisper.cpp Metal."""
from __future__ import annotations

from . import paths

import argparse
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import tempfile
import time
from typing import Dict, List, Tuple

from wechat_mcp.config import load_config
from wechat_mcp.db.media_crypto import decode_audio_to_wav

CACHE_DB = paths.CACHE_DB
MODEL_PATH = paths.MODEL_PATH
WHISPER_CLI = paths.WHISPER_CLI


def init_voice_cache(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=30)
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
    conn.commit()
    return conn


def collect_target_voices(
    media_dbs: List[Path],
    *,
    svr_ids: List[int],
    since_ts: int,
    cached_ids: set[int],
    limit: int,
    smoke: bool,
) -> List[Tuple[int, int, bytes]]:
    found: Dict[int, Tuple[int, bytes]] = {}
    for dbp in media_dbs:
        if not dbp.is_file():
            continue
        conn = sqlite3.connect(f"{dbp.resolve().as_uri()}?mode=ro", uri=True, timeout=15)
        try:
            if smoke:
                rows = conn.execute(
                    "SELECT svr_id, create_time, voice_data FROM VoiceInfo "
                    "WHERE voice_data IS NOT NULL AND length(voice_data) > 500 "
                    "ORDER BY create_time DESC LIMIT 1"
                ).fetchall()
            elif svr_ids:
                placeholders = ",".join("?" for _ in svr_ids)
                rows = conn.execute(
                    f"SELECT svr_id, create_time, voice_data FROM VoiceInfo "
                    f"WHERE svr_id IN ({placeholders}) AND voice_data IS NOT NULL",
                    svr_ids,
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT svr_id, create_time, voice_data FROM VoiceInfo "
                    "WHERE create_time >= ? AND voice_data IS NOT NULL "
                    "ORDER BY create_time DESC",
                    (since_ts,),
                ).fetchall()

            for sid_raw, ct_raw, blob in rows:
                if sid_raw is None or not blob:
                    continue
                sid = int(sid_raw)
                if not smoke and sid in cached_ids:
                    continue
                ct = int(ct_raw or 0)
                prev = found.get(sid)
                if prev is None or len(blob) > len(prev[1]):
                    found[sid] = (ct, bytes(blob))
                if smoke and found:
                    break
        finally:
            conn.close()
        if smoke and found:
            break

    items = [(sid, ct, blob) for sid, (ct, blob) in found.items()]
    items.sort(key=lambda x: x[1], reverse=True)
    if smoke:
        return items[:1]
    if limit > 0:
        return items[:limit]
    return items


def main() -> int:
    ap = argparse.ArgumentParser(description="Transcribe recent WeChat SILK/OPUS voices locally via whisper-cli.")
    ap.add_argument("--svr-ids", default="", help="Comma-separated VoiceInfo.svr_id values")
    ap.add_argument("--since-days", type=int, default=0, help="Query voices from last N days")
    ap.add_argument("--limit", type=int, default=15, help="Max voices to transcribe in one invocation")
    ap.add_argument("--smoke", action="store_true", help="Transcribe 1 real voice without writing DB")
    args = ap.parse_args()

    t0 = time.monotonic()
    if not MODEL_PATH.is_file():
        raise FileNotFoundError(f"Whisper model missing: {MODEL_PATH}")
    if not Path(WHISPER_CLI).is_file():
        raise FileNotFoundError(f"whisper-cli missing: {WHISPER_CLI}")

    target_ids: List[int] = []
    if args.svr_ids.strip():
        for part in args.svr_ids.split(","):
            part = part.strip()
            if part:
                target_ids.append(int(part))

    if not args.smoke and not target_ids and args.since_days <= 0:
        print(json.dumps({"found": 0, "processed": 0, "nonempty": 0, "errors": 0, "elapsed_sec": 0.0}))
        return 0

    mcp_cfg = load_config()
    msg_dir = mcp_cfg.decrypted_dir / "message"
    media_dbs = sorted(p for p in msg_dir.glob("media_*.db") if p.is_file() and not p.is_symlink())

    cached_ids: set[int] = set()
    if not args.smoke and CACHE_DB.is_file():
        cconn = sqlite3.connect(f"{CACHE_DB.resolve().as_uri()}?mode=ro", uri=True, timeout=30)
        try:
            cached_ids = {int(r[0]) for r in cconn.execute("SELECT svr_id FROM voice_transcripts").fetchall()}
        except sqlite3.Error:
            cached_ids = set()
        finally:
            cconn.close()

    since_ts = int(time.time()) - max(0, args.since_days) * 86400 if args.since_days > 0 else 0
    targets = collect_target_voices(
        media_dbs,
        svr_ids=target_ids,
        since_ts=since_ts,
        cached_ids=cached_ids,
        limit=args.limit,
        smoke=args.smoke,
    )
    if not targets:
        dt = round(time.monotonic() - t0, 2)
        print(json.dumps({"found": 0, "processed": 0, "nonempty": 0, "errors": 0, "elapsed_sec": dt}))
        return 0

    processed = 0
    nonempty = 0
    errors = 0
    smoke_dur = 0.0
    smoke_len = 0

    with tempfile.TemporaryDirectory(prefix="wechat_memory_voice_") as td:
        tmp_dir = Path(td)
        decoded: List[Tuple[int, Path, float]] = []
        for idx, (sid, _ct, blob) in enumerate(targets):
            wav_p = tmp_dir / f"v_{idx}_{sid}.wav"
            try:
                if blob.startswith(b"#!OPUS_RAW_V1"):
                    try:
                        info = decode_audio_to_wav(b"OPUS_RAW_V1" + blob[16:], wav_p, sample_rate=16000)
                    except Exception:
                        info = decode_audio_to_wav(b"OPUS_RAW_V1" + blob[13:], wav_p, sample_rate=16000)
                else:
                    info = decode_audio_to_wav(blob, wav_p, sample_rate=16000)
                dur = float(info.get("duration_ms") or 0) / 1000.0
                decoded.append((sid, wav_p, dur))
            except Exception:
                errors += 1

        runnable = [(sid, wp, dur) for sid, wp, dur in decoded if dur >= 0.15 and wp.is_file()]
        if runnable:
            cmd = [
                WHISPER_CLI,
                "-m",
                str(MODEL_PATH),
                "-l",
                "zh",
                "-bs",
                "1",
                "-otxt",
                "-nt",
                "-np",
                *[str(wp) for _, wp, _ in runnable],
            ]
            subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=180)

        results: List[Tuple[int, str, float]] = []
        for sid, wp, dur in decoded:
            if dur < 0.15:
                results.append((sid, "", dur))
                processed += 1
                continue
            txt_p = Path(f"{wp}.txt")
            if txt_p.is_file():
                txt = re.sub(r"\s+", " ", txt_p.read_text(encoding="utf-8", errors="replace")).strip()
                results.append((sid, txt, dur))
                processed += 1
                if txt:
                    nonempty += 1
                smoke_dur = dur
                smoke_len = len(txt)
            else:
                errors += 1

        if not args.smoke and results:
            conn = init_voice_cache(CACHE_DB)
            try:
                now_ts = int(time.time())
                conn.executemany(
                    "INSERT OR REPLACE INTO voice_transcripts (svr_id, text, duration_sec, model, updated_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    [(sid, txt, round(dur, 2), "whisper-cpp-large-v3-turbo-q5_0", now_ts) for sid, txt, dur in results],
                )
                conn.commit()
            finally:
                conn.close()

    dt = round(time.monotonic() - t0, 2)
    payload: Dict[str, object] = {
        "found": len(targets),
        "processed": processed,
        "nonempty": nonempty,
        "errors": errors,
        "elapsed_sec": dt,
    }
    if args.smoke:
        payload["smoke_dur_sec"] = round(smoke_dur, 2)
        payload["smoke_text_len"] = smoke_len
    print(json.dumps(payload, ensure_ascii=False))
    if args.smoke and (nonempty != 1 or errors != 0):
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
