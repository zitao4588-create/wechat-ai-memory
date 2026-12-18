#!/usr/bin/env python3
"""Colab L4 GPU SILK v3 + WAV batch transcriber (modulo-sharded parallel workers)."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import time
import traceback
from typing import Any
import wave


def decode_to_float32_16k(codec: str, payload: bytes, tmp_dir: Path) -> tuple[Any, float]:
    import numpy as np
    import pilk

    if codec == "wav":
        wf_path = tmp_dir / "in.wav"
        wf_path.write_bytes(payload)
        with wave.open(str(wf_path), "rb") as w:
            n = w.getnframes()
            sr = w.getframerate()
            pcm = w.readframes(n)
        arr = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
        return arr, len(arr) / max(1, sr)

    silk_p = tmp_dir / "in.silk"
    pcm_p = tmp_dir / "out.pcm"
    silk_p.write_bytes(payload)
    pilk.decode(str(silk_p), str(pcm_p), pcm_rate=16000)
    pcm_bytes = pcm_p.read_bytes()
    usable = len(pcm_bytes) - (len(pcm_bytes) % 2)
    if usable <= 0:
        return None, 0.0
    arr = np.frombuffer(pcm_bytes[:usable], dtype=np.int16).astype(np.float32) / 32768.0
    return arr, len(arr) / 16000.0


def main() -> int:
    ap = argparse.ArgumentParser(description="Transcribe packed WeChat voices on Colab GPU.")
    ap.add_argument("--db", default="/content/wechat_voices_pack.sqlite")
    ap.add_argument("--out", default="/content/voice_transcripts.jsonl")
    ap.add_argument("--smoke", type=int, default=0)
    ap.add_argument("--start-idx", type=int, default=1)
    ap.add_argument("--end-idx", type=int, default=99999999)
    ap.add_argument("--model", default="large-v3-turbo")
    ap.add_argument("--backend", choices=["faster-whisper", "openai-whisper"], default="faster-whisper")
    ap.add_argument("--no-vad", action="store_true")
    ap.add_argument("--num-shards", type=int, default=1)
    ap.add_argument("--shard-id", type=int, default=0)
    ap.add_argument("--cpu-threads", type=int, default=2)
    args = ap.parse_args()

    out_path = Path(args.out)
    done_ids = set()
    if out_path.is_file() and args.smoke == 0:
        with out_path.open("r", encoding="utf-8") as fh:
            for line in fh:
                try:
                    done_ids.add(int(json.loads(line)["svr_id"]))
                except Exception:
                    continue

    if args.backend == "faster-whisper":
        from faster_whisper import WhisperModel
        model = WhisperModel(
            args.model,
            device="cuda",
            compute_type="float16",
            cpu_threads=max(1, args.cpu_threads),
        )
    else:
        import whisper
        ow_name = "turbo" if "turbo" in args.model else args.model
        model = whisper.load_model(ow_name, device="cuda")

    conn = sqlite3.connect(args.db)
    limit_sql = f" LIMIT {int(args.smoke)}" if args.smoke > 0 else ""
    if args.num_shards > 1 and args.smoke == 0:
        rows = conn.execute(
            f"SELECT idx, svr_id, codec, payload FROM voices WHERE idx >= ? AND idx <= ? AND (idx % ? = ?) ORDER BY idx{limit_sql}",
            (args.start_idx, args.end_idx, args.num_shards, args.shard_id),
        ).fetchall()
    else:
        rows = conn.execute(
            f"SELECT idx, svr_id, codec, payload FROM voices WHERE idx >= ? AND idx <= ? ORDER BY idx{limit_sql}",
            (args.start_idx, args.end_idx),
        ).fetchall()
    conn.close()

    total_rows = len(rows)
    t0 = time.monotonic()
    ok = 0
    err = 0
    chars_tot = 0

    tmp_base = "/dev/shm" if os.path.isdir("/dev/shm") else None
    with tempfile.TemporaryDirectory(dir=tmp_base) as td:
        tmp_dir = Path(td)
        out_fh = out_path.open("a", encoding="utf-8") if args.smoke == 0 else None
        try:
            for i, (idx, svr_id, codec, payload) in enumerate(rows, 1):
                if svr_id in done_ids:
                    continue
                try:
                    audio, dur = decode_to_float32_16k(codec, bytes(payload), tmp_dir)
                    if audio is None or dur < 0.15:
                        rec = {"svr_id": int(svr_id), "text": "", "dur": round(dur, 2)}
                    else:
                        if args.backend == "faster-whisper":
                            segs, _info = model.transcribe(
                                audio,
                                language="zh",
                                beam_size=1,
                                vad_filter=(not args.no_vad),
                                condition_on_previous_text=False,
                            )
                            txt = "".join(s.text for s in segs).strip()
                        else:
                            res = model.transcribe(
                                audio,
                                language="zh",
                                fp16=True,
                                beam_size=1,
                                condition_on_previous_text=False,
                                verbose=False,
                            )
                            txt = (res.get("text") or "").strip()
                        rec = {"svr_id": int(svr_id), "text": txt, "dur": round(dur, 2)}
                    ok += 1
                    chars_tot += len(rec["text"])
                    if args.smoke > 0:
                        print(f"SAMPLE idx={idx} dur={dur:.2f} text_len={len(rec['text'])}", flush=True)
                except Exception:
                    rec = {"svr_id": int(svr_id), "text": "", "dur": 0.0}
                    err += 1
                    if args.smoke > 0:
                        print(f"SMOKE_ERR idx={idx}:\n{traceback.format_exc()}", flush=True)

                if out_fh is not None:
                    out_fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
                    if i % 100 == 0:
                        out_fh.flush()
                if i % 250 == 0 or args.smoke > 0:
                    dt = time.monotonic() - t0
                    rate = i / max(0.001, dt)
                    eta = (total_rows - i) / max(0.001, rate)
                    print(
                        f"SHARD={args.shard_id} PROGRESS {i}/{total_rows} ok={ok} err={err} chars={chars_tot} elapsed={dt:.1f}s eta={eta:.0f}s",
                        flush=True,
                    )
            if out_fh is not None:
                out_fh.flush()
        finally:
            if out_fh is not None:
                out_fh.close()

    dt = time.monotonic() - t0
    print(f"DONE shard={args.shard_id} backend={args.backend} no_vad={args.no_vad} total={total_rows} ok={ok} err={err} chars={chars_tot} elapsed={dt:.1f}s", flush=True)
    if args.smoke > 0 and (ok < max(1, args.smoke - 1) or chars_tot == 0):
        print("SMOKE_GATE_FAILED", flush=True)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
