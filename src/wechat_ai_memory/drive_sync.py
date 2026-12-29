#!/usr/bin/env python3
"""Incremental, privacy-redacted WeChat 4.x -> Google Drive Markdown sync for AI agents."""
from __future__ import annotations

from . import paths

import argparse
from collections import defaultdict
from datetime import datetime, timedelta, timezone
import html
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple
import unicodedata
import xml.etree.ElementTree as ET
import zipfile

from wechat_mcp.config import load_config
from wechat_mcp.crypto.sync import SyncManager
from wechat_mcp.db.media_crypto import decode_dat_bytes, parse_image_format_and_dimensions
from wechat_mcp.db.message_format import format_message_for_agent
from wechat_mcp.db.multimodal_index import VisionOCRBackend
from wechat_mcp.db.reader import HistoryReader
from wechat_mcp.db.shards import md5_table
from wechat_mcp.db.timeline import TimelineReader
from wechat_mcp.privacy import PrivacyPolicy, redact_message, redact_text

TZ_SH = timezone(timedelta(hours=8))
DEFAULT_CONFIG_PATH = paths.DEFAULT_CONFIG_PATH
STATE_PATH = paths.STATE_PATH
CACHE_DB = paths.CACHE_DB
TMP_SYNC_IMG_DIR = paths.TMP_ROOT / "wechat_memory_sync_img_batch"
MAX_AUTO_OCR_PER_RUN = 30
MAX_AUTO_VOICE_PER_RUN = 15
MAX_AUTO_FILES_PER_RUN = 10
TRANSCRIBE_CMD = [sys.executable, "-m", "wechat_ai_memory.transcribe_voices"]
PYMUPDF_BIN = paths.PYMUPDF_BIN
TEXTUTIL_BIN = paths.TEXTUTIL_BIN
RCLONE_BIN = paths.RCLONE_BIN
_HEX32_BYTES_RE = re.compile(rb"[0-9a-fA-F]{32}")
_MD5_ATTR_RE = re.compile(r'md5="([0-9a-fA-F]{32})"')
_YM_RE = re.compile(r"^\d{4}-\d{2}$")
_FMT_EXT = {
    "JPEG": ".jpg",
    "PNG": ".png",
    "GIF": ".gif",
    "WEBP": ".webp",
    "BMP": ".bmp",
    "TIFF": ".tiff",
}

_SYSTEM_USER_PREFIXES = (
    "gh_",
    "@placeholder",
    "newsapp",
    "qqwanggou",
    "brandsession",
    "notifymessage",
    "officialaccounts",
    "service_notification",
    "fmessage",
    "medianote",
    "floatbottle",
    "qmessage",
    "mphelper",
    "lbsapp",
    "shakeapp",
    "weixin",
)

_OTP_RE = re.compile(
    r"(?i)((?:验证码|动态码|校验码|安全码|一次性密码|verification\s*code|auth\s*code|otp)"
    r"[^\d\n]{0,10})(\d{4,8})(?!\d)"
)
_SECRET_KV_RE = re.compile(
    r"(?i)((?:密码|password|passwd|pwd|secret|access_token|refresh_token|api_key)"
    r"[\s:：=]+)([^\s,，;；\n]{4,})"
)
_TIME_CLUE_RE = re.compile(
    r"(?:\d{1,2}[:：点]\d{0,2}|"
    r"周[一二三四五六日天]|"
    r"礼拜[一二三四五六日天]|"
    r"\d{1,2}月\d{1,2}[日号]|"
    r"今[天晚早]|明[天早晚]|后天|大后天|下周|下个月|月底|号之前|前完成|前发)"
)


def extra_redact_text(text: Any) -> str:
    """Apply wechat-mcp PII redaction plus OTP/password safeguards."""
    base, _ = redact_text(text, redact_urls=False)
    out = _OTP_RE.sub(r"\1[REDACTED_CODE]", base)
    out = _SECRET_KV_RE.sub(r"\1[REDACTED_SECRET]", out)
    return out


_PAY_SUBTYPE_LABELS = {
    "1": "发起转账",
    "3": "已收款",
    "4": "已退还",
    "7": "已过期",
    "8": "发起收款/转账",
    "9": "已收款/确认",
    "10": "已过期/退回",
}


def _enrich_special_appmsg(raw: Any, msg_type: int, sub_type: int) -> Optional[str]:
    """Provide richer text for transfers (2000), red packets (2001), and merged forwards (19)."""
    if msg_type != 49 or sub_type not in (19, 2000, 2001):
        return None
    raw_s = str(raw or "")
    idx = raw_s.find("<msg")
    if idx < 0:
        return None
    try:
        root = ET.fromstring(raw_s[idx:])
    except Exception:
        return None

    if sub_type == 2000:
        ps = (root.findtext(".//wcpayinfo/paysubtype") or "").strip()
        feedesc = (root.findtext(".//wcpayinfo/feedesc") or "").strip()
        memo = (root.findtext(".//wcpayinfo/pay_memo") or "").strip()
        st_lbl = _PAY_SUBTYPE_LABELS.get(ps, f"状态{ps or '?'}")
        parts = [p for p in [feedesc, st_lbl, f"备注:{memo}" if memo else ""] if p]
        return f"[转账] {' · '.join(parts)}" if parts else "[转账]"

    if sub_type == 2001:
        title = (
            root.findtext(".//wcpayinfo/sendertitle")
            or root.findtext(".//wcpayinfo/receivertitle")
            or root.findtext(".//appmsg/title")
            or ""
        ).strip()
        return f"[红包] {title}" if title else "[红包]"

    if sub_type == 19:
        title = (root.findtext(".//appmsg/title") or "聊天记录").strip()
        rec_raw = (root.findtext(".//appmsg/recorditem") or root.findtext(".//recorditem") or "").strip()
        snippets: List[str] = []
        if rec_raw:
            unesc = html.unescape(rec_raw)
            ridx = unesc.find("<")
            if ridx >= 0:
                try:
                    rec_root = ET.fromstring(unesc[ridx:])
                    for di in (rec_root.findall(".//datalist/dataitem") or rec_root.findall(".//dataitem"))[:4]:
                        sn = (di.findtext("sourcename") or "").strip()
                        dd = (di.findtext("datadesc") or di.findtext("datatitle") or "").strip()
                        if dd:
                            snippets.append(f"{sn}:{dd[:50]}" if sn else dd[:50])
                except Exception:
                    pass
        if snippets:
            return f"[合并转发] {title} | {' / '.join(snippets)}"
        return None


def _norm_filename(name: str) -> str:
    return unicodedata.normalize("NFKC", str(name or "")).strip().casefold()


def load_enrichment_maps(
    cache_db: Path,
) -> Tuple[Dict[int, str], Dict[str, Tuple[str, int, int, str]], Dict[str, Tuple[str, str]]]:
    """Load persisted voice transcripts, image OCR, and file text excerpts."""
    voice_map: Dict[int, str] = {}
    ocr_map: Dict[str, Tuple[str, int, int, str]] = {}
    file_map: Dict[str, Tuple[str, str]] = {}
    if not cache_db.is_file():
        return voice_map, ocr_map, file_map
    conn = sqlite3.connect(f"{cache_db.resolve().as_uri()}?mode=ro", uri=True, timeout=30)
    try:
        try:
            for sid, txt in conn.execute(
                "SELECT svr_id, text FROM voice_transcripts WHERE text != ''"
            ).fetchall():
                voice_map[int(sid)] = str(txt)
        except sqlite3.Error:
            pass
        try:
            for key, txt, w, h, rel in conn.execute(
                "SELECT img_key, text, width, height, drive_rel_path FROM image_ocr"
            ).fetchall():
                ocr_map[str(key).lower()] = (
                    str(txt or ""),
                    int(w or 0),
                    int(h or 0),
                    str(rel or ""),
                )
        except sqlite3.Error:
            pass
        try:
            for fn_norm, excerpt, rel in conn.execute(
                "SELECT file_name_norm, text_excerpt, drive_rel_path FROM file_texts"
            ).fetchall():
                file_map[str(fn_norm)] = (str(excerpt or ""), str(rel or ""))
        except sqlite3.Error:
            pass
    finally:
        conn.close()
    return voice_map, ocr_map, file_map


def attach_48h_image_keys(messages: List[Dict[str, Any]], decrypted_dir: Path) -> List[str]:
    """Attach 32-hex packed_info_data / XML md5 keys onto type=3 rolling messages."""
    groups: Dict[Tuple[str, str], List[Dict[str, Any]]] = defaultdict(list)
    for m in messages:
        if int(m.get("type") or 0) != 3:
            continue
        shard = str(m.get("shard") or "").strip()
        sess = str(m.get("session") or "").strip()
        if shard and sess:
            tname = sess if sess.startswith("Msg_") else md5_table(sess)
            groups[(shard, tname)].append(m)

    seen_keys: List[str] = []
    seen_set: Set[str] = set()
    by_shard: Dict[str, List[Tuple[str, List[Dict[str, Any]]]]] = defaultdict(list)
    for (shard, tname), items in groups.items():
        by_shard[shard].append((tname, items))

    for shard, table_batches in by_shard.items():
        db_path = decrypted_dir / "message" / shard
        if not db_path.is_file():
            continue
        conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=15)
        try:
            for tname, items in table_batches:
                lids = [int(x.get("local_id") or 0) for x in items if int(x.get("local_id") or 0) > 0]
                if not lids:
                    continue
                placeholders = ",".join("?" for _ in lids)
                lid_to_keys: Dict[int, List[str]] = {}
                try:
                    rows = conn.execute(
                        f"SELECT local_id, packed_info_data FROM {tname} WHERE local_id IN ({placeholders})",
                        lids,
                    ).fetchall()
                    for lid, pdata in rows:
                        if isinstance(pdata, (bytes, bytearray)) and pdata:
                            ks = [match.group(0).decode("ascii").lower() for match in _HEX32_BYTES_RE.finditer(bytes(pdata))]
                            if ks:
                                lid_to_keys[int(lid)] = ks
                except sqlite3.Error:
                    continue
                for m in items:
                    lid = int(m.get("local_id") or 0)
                    ks = list(lid_to_keys.get(lid, ()))
                    m_xml = _MD5_ATTR_RE.search(str(m.get("content") or ""))
                    if m_xml:
                        xk = m_xml.group(1).lower()
                        if xk not in ks:
                            ks.append(xk)
                    if ks:
                        m["_img_keys"] = ks
                        for k in ks:
                            if k not in seen_set:
                                seen_set.add(k)
                                seen_keys.append(k)
        finally:
            conn.close()
    return seen_keys


def auto_ocr_recent_images(
    keys_needed: List[str],
    *,
    mcp_cfg: Any,
    sync_cfg: Dict[str, Any],
    ocr_map: Dict[str, Tuple[str, int, int, str]],
    dry_run: bool,
) -> int:
    """Auto-decrypt, Vision-OCR, upload, and cache up to MAX_AUTO_OCR_PER_RUN uncached 48h images."""
    if dry_run or not keys_needed:
        return 0
    missing = {k for k in keys_needed if k not in ocr_map}
    if not missing:
        return 0
    attach_dir = mcp_cfg.wechat_base_dir / "msg" / "attach"
    if not attach_dir.is_dir():
        return 0

    best_dat: Dict[str, Tuple[int, Path, str]] = {}
    for p in attach_dir.rglob("*.dat"):
        if not p.is_file() or p.is_symlink():
            continue
        name = p.name
        if name.endswith("_t.dat") or "_t." in name:
            continue
        stem_key = p.stem.lower().split("_")[0]
        if stem_key not in missing:
            continue
        try:
            st = p.stat()
        except OSError:
            continue
        if st.st_size <= 0:
            continue
        ym = "unknown"
        for part in p.parts:
            if _YM_RE.fullmatch(part):
                ym = part
                break
        if ym == "unknown":
            ym = datetime.fromtimestamp(st.st_mtime, tz=TZ_SH).strftime("%Y-%m")
        prev = best_dat.get(stem_key)
        if prev is None or st.st_size > prev[0]:
            best_dat[stem_key] = (st.st_size, p, ym)

    todo = sorted(
        ((k, v[1], v[2]) for k, v in best_dat.items()),
        key=lambda x: x[2],
        reverse=True,
    )[:MAX_AUTO_OCR_PER_RUN]
    if not todo:
        return 0

    keys_data = json.loads(mcp_cfg.keys_file.read_text(encoding="utf-8"))
    aes_key = keys_data.get("_image_aes_key")
    xor_key = keys_data.get("_image_xor_key")
    if isinstance(xor_key, str):
        xor_key = int(xor_key, 16) if xor_key.startswith("0x") else int(xor_key)

    if TMP_SYNC_IMG_DIR.exists():
        shutil.rmtree(TMP_SYNC_IMG_DIR, ignore_errors=True)
    TMP_SYNC_IMG_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(TMP_SYNC_IMG_DIR, 0o700)

    processed = 0
    try:
        decoded_records: List[Tuple[str, Path, int, int, str]] = []
        for img_key, dat_path, ym in todo:
            try:
                plain, _container = decode_dat_bytes(dat_path.read_bytes(), aes_key=aes_key, xor_key=xor_key)
                fmt, w, h = parse_image_format_and_dimensions(plain)
                ext = _FMT_EXT.get(fmt.upper(), ".jpg")
                ym_dir = TMP_SYNC_IMG_DIR / ym
                ym_dir.mkdir(parents=True, exist_ok=True)
                out_file = ym_dir / f"{img_key}{ext}"
                out_file.write_bytes(plain)
                decoded_records.append((img_key, out_file, w, h, f"media/images/{ym}/{img_key}{ext}"))
            except Exception:
                continue

        if not decoded_records:
            return 0

        ocr_res = VisionOCRBackend(batch_size=25, timeout_seconds=90).extract_batch(
            [rec[1] for rec in decoded_records]
        )
        remote = paths.resolve_rclone_target(str(sync_cfg["rclone_remote"]), "media/images", ensure_local_dir=True)
        subprocess.run(
            [RCLONE_BIN, "copy", str(TMP_SYNC_IMG_DIR), remote, "--transfers", "4", "--checkers", "4"],
            check=True,
            capture_output=True,
            text=True,
        )

        CACHE_DB.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(CACHE_DB), timeout=30)
        try:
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
            now_ts = int(time.time())
            for img_key, out_file, w, h, rel in decoded_records:
                txt = re.sub(r"\s+", " ", ocr_res.get(str(out_file), "") or "").strip()
                conn.execute(
                    "INSERT OR REPLACE INTO image_ocr (img_key, text, width, height, drive_rel_path, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (img_key, txt, w, h, rel, now_ts),
                )
                ocr_map[img_key] = (txt, w, h, rel)
                processed += 1
            conn.commit()
        finally:
            conn.close()
    finally:
        shutil.rmtree(TMP_SYNC_IMG_DIR, ignore_errors=True)
    return processed


def auto_transcribe_recent_voices(
    messages: List[Dict[str, Any]],
    *,
    voice_map: Dict[int, str],
    dry_run: bool,
) -> int:
    """Invoke transient whisper.cpp Metal subprocess only when uncached 48h voices exist."""
    if dry_run:
        return 0
    candidates: List[Tuple[int, int]] = []
    seen_sids: Set[int] = set()
    for m in messages:
        if int(m.get("type") or 0) != 34:
            continue
        sid = int(m.get("server_id") or m.get("svr_id") or 0)
        if sid <= 0 or sid in voice_map or sid in seen_sids:
            continue
        seen_sids.add(sid)
        candidates.append((int(m.get("create_time") or 0), sid))
    if not candidates:
        return 0
    candidates.sort(key=lambda x: x[0], reverse=True)
    target_ids = [sid for _, sid in candidates[:MAX_AUTO_VOICE_PER_RUN]]

    subprocess.run(
        [
            *TRANSCRIBE_CMD,
            "--svr-ids",
            ",".join(str(x) for x in target_ids),
            "--limit",
            str(MAX_AUTO_VOICE_PER_RUN),
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=180,
    )
    if not CACHE_DB.is_file():
        return 0
    loaded = 0
    conn = sqlite3.connect(f"{CACHE_DB.resolve().as_uri()}?mode=ro", uri=True, timeout=30)
    try:
        placeholders = ",".join("?" for _ in target_ids)
        for sid, txt in conn.execute(
            f"SELECT svr_id, text FROM voice_transcripts WHERE svr_id IN ({placeholders}) AND text != ''",
            target_ids,
        ).fetchall():
            voice_map[int(sid)] = str(txt)
            loaded += 1
    finally:
        conn.close()
    return loaded


def _extract_office_xml_text(path: Path, ext: str) -> str:
    texts: List[str] = []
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


def _extract_file_excerpt(path: Path, max_chars: int = 600) -> str:
    try:
        if path.stat().st_size > 50 * 1024 * 1024:
            return ""
    except OSError:
        return ""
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
            raw_txt = _extract_office_xml_text(path, ext)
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


def auto_cache_and_upload_recent_files(
    messages: List[Dict[str, Any]],
    *,
    mcp_cfg: Any,
    sync_cfg: Dict[str, Any],
    file_map: Dict[str, Tuple[str, str]],
    dry_run: bool,
) -> int:
    """Extract text excerpts and upload uncached 48h local files to media/files/."""
    if dry_run:
        return 0
    missing_norms: Set[str] = set()
    for m in messages:
        if int(m.get("type") or 0) != 49 or int(m.get("sub_type") or 0) != 6:
            continue
        raw_s = str(m.get("content") or "")
        idx = raw_s.find("<")
        if idx < 0:
            continue
        try:
            root = ET.fromstring(raw_s[idx:])
            fname = (root.findtext(".//appmsg/title") or root.findtext(".//appattach/title") or "").strip()
        except Exception:
            fname = ""
        if fname:
            fn_norm = _norm_filename(fname)
            if fn_norm and fn_norm not in file_map:
                missing_norms.add(fn_norm)
    if not missing_norms:
        return 0

    msg_file_dir = mcp_cfg.wechat_base_dir / "msg" / "file"
    if not msg_file_dir.is_dir():
        return 0

    matched_by_norm: Dict[str, Tuple[float, Path]] = {}
    for p in msg_file_dir.rglob("*"):
        if not p.is_file() or p.is_symlink():
            continue
        fn_norm = _norm_filename(p.name)
        if fn_norm not in missing_norms:
            continue
        try:
            mt = p.stat().st_mtime
        except OSError:
            continue
        prev = matched_by_norm.get(fn_norm)
        if prev is None or mt > prev[0]:
            matched_by_norm[fn_norm] = (mt, p)

    targets = sorted(matched_by_norm.items(), key=lambda x: x[1][0], reverse=True)[:MAX_AUTO_FILES_PER_RUN]
    if not targets:
        return 0

    remote_base = paths.resolve_rclone_target(str(sync_cfg["rclone_remote"]), "media/files", ensure_local_dir=True)
    CACHE_DB.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(CACHE_DB), timeout=30)
    processed = 0
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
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
        now_ts = int(time.time())
        for fn_norm, (_mt, p) in targets:
            rel = p.relative_to(msg_file_dir).as_posix()
            drive_rel = f"media/files/{rel}"
            sz = p.stat().st_size
            excerpt = _extract_file_excerpt(p, max_chars=600)
            subprocess.run(
                [RCLONE_BIN, "copyto", str(p), f"{remote_base}/{rel}"],
                check=True,
                capture_output=True,
                text=True,
                timeout=180,
            )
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
                (fn_norm, p.name, drive_rel, sz, excerpt, now_ts),
            )
            file_map[fn_norm] = (excerpt, drive_rel)
            processed += 1
        conn.commit()
    finally:
        conn.close()
    return processed


def format_and_clean_message(
    msg: Dict[str, Any],
    *,
    redact_pii: bool = True,
    voice_map: Optional[Dict[int, str]] = None,
    ocr_map: Optional[Dict[str, Tuple[str, int, int, str]]] = None,
    file_map: Optional[Dict[str, Tuple[str, str]]] = None,
) -> str:
    """Format WeChat raw/XML message via wechat-mcp agent formatter, then embed inline enrichments."""
    raw = msg.get("content")
    msg_type = int(msg.get("type") or 1)
    sub_type = int(msg.get("sub_type") or 0)
    sender_wxid = str(msg.get("sender_wxid") or "") or None
    s = _enrich_special_appmsg(raw, msg_type, sub_type) or ""
    if not s:
        formatted = format_message_for_agent(
            raw,
            msg_type,
            sub_type,
            sender_wxid=sender_wxid,
            max_chars=500,
        )
        s = str(formatted.get("text") or "").strip()
    if not s:
        s = f"[{msg.get('type_name') or '消息'}]"

    if msg_type == 34 and voice_map:
        svr_id = int(msg.get("server_id") or msg.get("svr_id") or 0)
        tr = voice_map.get(svr_id, "")
        if tr:
            s = f"{s} [语音转写] {tr[:500]}"
    elif msg_type == 3 and ocr_map:
        candidates = list(msg.get("_img_keys") or ())
        m_xml = _MD5_ATTR_RE.search(str(raw or ""))
        if m_xml and m_xml.group(1).lower() not in candidates:
            candidates.append(m_xml.group(1).lower())
        for k in candidates:
            if k in ocr_map:
                ocr_txt, w, h, rel = ocr_map[k]
                if w > 0 and h > 0:
                    s = f"[图片 {w}x{h}]"
                if ocr_txt:
                    s = f"{s} [图片OCR] {ocr_txt[:350]}"
                if rel:
                    s = f"{s} [原图: {rel}]"
                break
    elif msg_type == 49 and sub_type == 6 and file_map:
        raw_s = str(raw or "")
        idx = raw_s.find("<")
        fname = ""
        if idx >= 0:
            try:
                root = ET.fromstring(raw_s[idx:])
                fname = (root.findtext(".//appmsg/title") or root.findtext(".//appattach/title") or "").strip()
            except Exception:
                fname = ""
        if fname and _norm_filename(fname) in file_map:
            excerpt, rel = file_map[_norm_filename(fname)]
            if excerpt:
                s = f"{s} [文件摘要] {excerpt[:350]}"
            if rel:
                s = f"{s} [文件: {rel}]"

    if redact_pii:
        s = extra_redact_text(s)
    s = re.sub(r"\s+", " ", s).strip()
    if len(s) > 900:
        s = s[:900] + "…(已截断)"
    return s


def clean_summary_text(raw: Any, *, redact_pii: bool = True) -> str:
    s = str(raw or "").strip()
    if not s:
        return "[新消息]"
    if redact_pii:
        s = extra_redact_text(s)
    s = re.sub(r"\s+", " ", s).strip()
    return s[:300]


def load_official_usernames(contact_db: Path) -> Set[str]:
    """Return usernames marked as official/verified service accounts in contact.db."""
    officials: Set[str] = set()
    if not contact_db.is_file():
        return officials
    try:
        conn = sqlite3.connect(f"file:{contact_db.resolve().as_posix()}?mode=ro", uri=True)
        try:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(contact);").fetchall()}
            if "username" in cols and "verify_flag" in cols:
                for row in conn.execute(
                    "SELECT username FROM contact WHERE verify_flag IS NOT NULL AND verify_flag != 0;"
                ).fetchall():
                    if row[0]:
                        officials.add(str(row[0]))
        finally:
            conn.close()
    except sqlite3.Error:
        pass
    return officials


def is_official_or_system_session(
    session_id: str,
    *,
    is_group: bool,
    official_set: Set[str],
) -> bool:
    if is_group:
        return False
    sid = (session_id or "").strip()
    if not sid:
        return True
    if sid in official_set:
        return True
    low = sid.lower()
    if low.startswith(_SYSTEM_USER_PREFIXES) or sid.isdigit():
        return True
    return False


def load_sync_config(path: Path) -> Dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def first_daily_midnight(midnight, last_uploaded, retention):
    start = midnight - timedelta(days=1)
    if last_uploaded:
        last = datetime.fromisoformat(last_uploaded).astimezone(TZ_SH)
        gap_start = last.replace(hour=0, minute=0, second=0, microsecond=0)
        start = min(start, max(gap_start, midnight - timedelta(days=max(1, retention))))
    return start


def compute_source_watermark(db_dir: Path) -> str:
    """Compute lightweight mtime+size fingerprint of WeChat session/message DBs and WALs."""
    candidates: List[Path] = []
    for sub in ("session", "message", "contact"):
        d = db_dir / sub
        if d.is_dir():
            for p in sorted(d.iterdir()):
                if p.name.endswith((".db", ".db-wal")):
                    candidates.append(p)
    parts: List[str] = []
    for p in candidates:
        try:
            st = p.stat()
            parts.append(f"{p.name}:{st.st_mtime_ns}:{st.st_size}")
        except OSError:
            continue
    return "|".join(parts)


def is_self_message(msg: Dict[str, Any], self_wxid: str) -> bool:
    """Detect whether a message was sent by the local account owner."""
    if msg.get("is_sender") in (True, 1):
        return True
    if msg.get("status") == 2:
        return True
    swx = str(msg.get("sender_wxid") or "").strip().casefold()
    own = (self_wxid or "").strip().casefold()
    own_base = own.rsplit("_", 1)[0] if "_" in own else own
    if swx and (swx == own or (own_base and swx == own_base)):
        return True
    sender_name = str(msg.get("sender") or "").strip().casefold()
    return sender_name in {"我", "me", "self"}


def matches_keywords(text: str, keywords: Sequence[str]) -> List[str]:
    low = text.casefold()
    hits = [kw for kw in keywords if kw and kw.casefold() in low]
    if _TIME_CLUE_RE.search(text) and "时间线索" not in hits:
        hits.append("时间线索")
    return hits


def format_ts(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=TZ_SH).strftime("%Y-%m-%d %H:%M:%S")


def format_date(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=TZ_SH).strftime("%Y-%m-%d")


def format_hms(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=TZ_SH).strftime("%H:%M:%S")


def filter_messages_by_allowlist(
    messages: List[Dict[str, Any]],
    include_only_groups: Sequence[str],
) -> List[Dict[str, Any]]:
    if not include_only_groups:
        return messages
    allowed = {x.strip().casefold() for x in include_only_groups if x and x.strip()}
    kept: List[Dict[str, Any]] = []
    for m in messages:
        if not m.get("is_group"):
            kept.append(m)
            continue
        disp = str(m.get("session_display_name") or "").strip().casefold()
        sess = str(m.get("session") or "").strip().casefold()
        if disp in allowed or sess in allowed:
            kept.append(m)
    return kept


def render_rolling_markdown(
    *,
    now_dt: datetime,
    rolling_hours: int,
    messages: List[Dict[str, Any]],
    unread_sessions: List[Dict[str, Any]],
    self_wxid: str,
    cfg: Dict[str, Any],
    voice_map: Optional[Dict[int, str]] = None,
    ocr_map: Optional[Dict[str, Tuple[str, int, int, str]]] = None,
    file_map: Optional[Dict[str, Tuple[str, str]]] = None,
) -> str:
    keywords: List[str] = list(cfg.get("priority_keywords") or [])
    redact_pii = bool(cfg.get("redact_pii", True))
    max_per_dm = int(cfg.get("max_messages_per_dm", 40))
    max_per_group = int(cfg.get("max_messages_per_group", 60))
    max_chars = int(cfg.get("max_rolling_chars", 90000))
    unread_cutoff_ts = int((now_dt - timedelta(days=int(cfg.get("unread_max_age_days", 14)))).timestamp())

    dm_msgs: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    grp_msgs: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    clue_items: List[Tuple[int, str, str, str, str]] = []

    recent_unread = [
        s
        for s in unread_sessions
        if int(s.get("unread_count") or 0) > 0
        and int(s.get("last_timestamp") or 0) >= unread_cutoff_ts
    ]
    unread_by_session = {
        str(s.get("username") or ""): int(s.get("unread_count") or 0)
        for s in recent_unread
    }

    for m in messages:
        sess = str(m.get("session") or "")
        disp = str(m.get("session_display_name") or sess)
        text = format_and_clean_message(
            m,
            redact_pii=redact_pii,
            voice_map=voice_map,
            ocr_map=ocr_map,
            file_map=file_map,
        )
        m_copy = dict(m)
        m_copy["_clean_text"] = text
        m_copy["_is_self"] = is_self_message(m, self_wxid)
        m_copy["_hits"] = matches_keywords(text, keywords)

        if m.get("is_group"):
            grp_msgs[sess].append(m_copy)
        else:
            dm_msgs[sess].append(m_copy)

        if m_copy["_hits"]:
            sender = "我" if m_copy["_is_self"] else (str(m.get("sender") or "未知"))
            clue_items.append(
                (int(m.get("create_time") or 0), disp, sender, text, ",".join(m_copy["_hits"][:3]))
            )

    unread_dms = [s for s in recent_unread if not s.get("is_group")]
    unread_grps = [s for s in recent_unread if s.get("is_group")]

    lines: List[str] = [
        f"# 微信最新动态（近 {rolling_hours} 小时）",
        "",
        f"- **同步时间**：`{now_dt.strftime('%Y-%m-%d %H:%M:%S %z')}`",
        f"- **统计范围**：近 `{rolling_hours}` 小时共 `{len(messages)}` 条{'脱敏' if redact_pii else '完整原文'}消息（私聊 `{len(dm_msgs)}` 个会话 / 群聊 `{len(grp_msgs)}` 个群）",
        f"- **近 {int(cfg.get('unread_max_age_days', 14))} 天未读会话**：私聊 `{len(unread_dms)}` 个，群聊 `{len(unread_grps)}` 个（已过滤公众号与系统号）",
        f"- **疑似时间/约定/待办线索**：`{len(clue_items)}` 条",
        "",
        "> **给 AI 助手（ChatGPT Dot / Gemini / 本地 Agent）的读取指引**：",
        "> 1. 优先检查「一、私聊未读与待回复」和「二、疑似时间/约定/待办线索」；",
        "> 2. 群聊按未读数和关键词命中排序，可直接跳过无关键信息的闲聊；",
        "> 3. 历史某天完整对话请检索同目录 `daily/YYYY-MM-DD.md`。",
        "",
        "---",
        "",
        "## 一、私聊动态（防漏人找我 / 待回复优先）",
        "",
    ]

    def _dm_sort_key(item: Tuple[str, List[Dict[str, Any]]]) -> Tuple[int, int, int]:
        sess, msgs = item
        unread = unread_by_session.get(sess, 0)
        last_not_self = 1 if (msgs and not msgs[-1]["_is_self"]) else 0
        last_ts = int(msgs[-1].get("create_time") or 0) if msgs else 0
        return (-min(unread, 1), -last_not_self, -last_ts)

    if not dm_msgs and not unread_dms:
        lines.append("_近 48 小时暂无私聊消息。_")
        lines.append("")
    else:
        for sess, msgs in sorted(dm_msgs.items(), key=_dm_sort_key):
            disp = str(msgs[-1].get("session_display_name") or sess)
            unread = unread_by_session.get(sess, 0)
            last_is_self = msgs[-1]["_is_self"]
            status_tag = "⏳ 对方最后发言（待我确认是否需回复）" if not last_is_self else "✅ 我最后发言"
            unread_tag = f" | 🔴 未读 {unread} 条" if unread > 0 else ""
            lines.append(f"### 私聊：{disp}（{status_tag}{unread_tag}）")
            if len(msgs) > max_per_dm:
                omitted = len(msgs) - max_per_dm
                lines.append(f"- _早期 {omitted} 条已略，完整记录见 `daily/`_")
                msgs = msgs[-max_per_dm:]
            for m in msgs:
                ts_s = format_ts(int(m.get("create_time") or 0))
                who = "我" if m["_is_self"] else disp
                lines.append(f"- `{ts_s}` **{who}**: {m['_clean_text']}")
            lines.append("")

        for s in unread_dms[:20]:
            uname = str(s.get("username") or "")
            if uname and uname not in dm_msgs:
                disp = str(s.get("display_name") or uname)
                summary = clean_summary_text(s.get("summary"), redact_pii=redact_pii)
                lines.append(
                    f"### 私聊：{disp}（🔴 未读 {s.get('unread_count', 0)} 条 | 最近时间 {s.get('last_time', '')}）"
                )
                lines.append(f"- 摘要: {summary}")
                lines.append("")

    lines.extend(["---", "", "## 二、疑似时间 / 约定 / 待办线索（自动预筛）", ""])
    if not clue_items:
        lines.append("_未命中预设时间/待办关键词。_")
        lines.append("")
    else:
        clue_items_sorted = sorted(clue_items, key=lambda x: x[0], reverse=True)[:80]
        for ts, disp, sender, text, tags in clue_items_sorted:
            lines.append(f"- `{format_ts(ts)}` **[{disp}]** {sender}（`{tags}`）: {text}")
        lines.append("")

    lines.extend(["---", "", "## 三、群聊动态（按未读与重要线索排序）", ""])

    def _grp_sort_key(item: Tuple[str, List[Dict[str, Any]]]) -> Tuple[int, int, int]:
        sess, msgs = item
        unread = unread_by_session.get(sess, 0)
        hit_cnt = sum(1 for m in msgs if m["_hits"])
        last_ts = int(msgs[-1].get("create_time") or 0) if msgs else 0
        return (-min(unread, 1), -hit_cnt, -last_ts)

    if not grp_msgs:
        lines.append("_近 48 小时暂无群聊消息。_")
        lines.append("")
    else:
        for sess, msgs in sorted(grp_msgs.items(), key=_grp_sort_key):
            disp = str(msgs[-1].get("session_display_name") or sess)
            unread = unread_by_session.get(sess, 0)
            hit_cnt = sum(1 for m in msgs if m["_hits"])
            badge_parts = [f"共 {len(msgs)} 条"]
            if unread > 0:
                badge_parts.append(f"🔴 未读 {unread} 条")
            if hit_cnt > 0:
                badge_parts.append(f"📌 关键线索 {hit_cnt} 条")
            lines.append(f"### 群聊：{disp}（{' | '.join(badge_parts)}）")
            if len(msgs) > max_per_group:
                omitted = len(msgs) - max_per_group
                lines.append(f"- _早期 {omitted} 条已略，完整记录见 `daily/`_")
                msgs = msgs[-max_per_group:]
            for m in msgs:
                ts_s = format_ts(int(m.get("create_time") or 0))
                who = "我" if m["_is_self"] else str(m.get("sender") or "群成员")
                mark = " **[!线索]**" if m["_hits"] else ""
                lines.append(f"- `{ts_s}` **{who}**{mark}: {m['_clean_text']}")
            lines.append("")
            if sum(len(l) + 1 for l in lines) >= max_chars:
                lines.append("_已达到单文件可读上限，剩余低优先级群聊请查看 `daily/YYYY-MM-DD.md`。_")
                lines.append("")
                break

    return "\n".join(lines)


def render_daily_markdown(
    date_str: str,
    msgs: List[Dict[str, Any]],
    *,
    self_wxid: str,
    redact_pii: bool,
    voice_map: Optional[Dict[int, str]] = None,
    ocr_map: Optional[Dict[str, Tuple[str, int, int, str]]] = None,
    file_map: Optional[Dict[str, Tuple[str, str]]] = None,
) -> str:
    by_session: Dict[str, int] = defaultdict(int)
    for m in msgs:
        disp = str(m.get("session_display_name") or m.get("session") or "")
        by_session[disp] += 1

    lines: List[str] = [
        f"# 微信聊天归档 {date_str}",
        "",
        f"- **消息总数**：`{len(msgs)}` 条（{'已脱敏' if redact_pii else '完整原文'}，时区 `Asia/Shanghai`）",
        f"- **活跃会话**：`{len(by_session)}` 个",
        "",
        "## 会话活跃统计",
        "",
    ]
    for disp, cnt in sorted(by_session.items(), key=lambda x: -x[1])[:40]:
        lines.append(f"- {disp}: {cnt} 条")
    lines.extend(["", "## 按时间顺序流水", ""])

    for m in sorted(msgs, key=lambda x: (int(x.get("create_time") or 0), int(x.get("local_id") or 0))):
        ts = int(m.get("create_time") or 0)
        disp = str(m.get("session_display_name") or m.get("session") or "")
        kind = "群" if m.get("is_group") else "私"
        who = "我" if is_self_message(m, self_wxid) else str(m.get("sender") or "未知")
        text = format_and_clean_message(
            m,
            redact_pii=redact_pii,
            voice_map=voice_map,
            ocr_map=ocr_map,
            file_map=file_map,
        )
        lines.append(f"- `{format_hms(ts)}` [{kind}·{disp}] **{who}**: {text}")
    lines.append("")
    return "\n".join(lines)


def render_guide_markdown(cfg: Dict[str, Any], now_dt: datetime) -> str:
    excluded_c = ", ".join(cfg.get("excluded_contacts") or []) or "无"
    excluded_g = ", ".join(cfg.get("excluded_groups") or []) or "无"
    include_g = ", ".join(cfg.get("include_only_groups") or []) or "全部非屏蔽群"
    redact_flag = bool(cfg.get("redact_pii", True))
    return "\n".join(
        [
            "# 微信消息同步说明（跨 AI 读取入口）",
            "",
            f"- **最近更新**：`{now_dt.strftime('%Y-%m-%d %H:%M:%S %z')}`",
            "- **同步目标路径**：由 `config.json` 中 `rclone_remote` 决定（支持 Google Drive、WebDAV/坚果云或本地 Obsidian 目录）",
            "- **双视图与媒体全量目录结构**：",
            "  - `00-微信最新动态（近48小时）.md`：每 15 分钟自动刷新，遇新语音自动触发本机瞬时转写、遇新图自动 Vision OCR、遇新文件自动抽正文并上传 `media/`，全部直接内联上下文。",
            "  - `archive/00-历史归档总索引.md` 与 `archive/YYYY/YYYY-MM.md`：按全局时间线（2019–2026）按月串联（每日 03:30 自动追更当月，每周日全量刷新总索引），全要素内联在原消息中。",
            "  - `chats/00-会话目录索引.md` 与 `chats/<会话名>.md`：按联系人/群聊各自独立成册的连续上下文视图（每日 03:30 自动追更近 7 天活跃会话，每周日全量刷新目录与合集）。",
            "  - `daily/YYYY-MM-DD.md`：近期按天流水，快速核对近几日对话细节。",
            "  - `media/`：`media/images/YYYY-MM/`（已解密可预览原图）、`media/files/`（原始收发文档安装包）、`media/videos/`（原始视频，每日 03:30 增量补全）。",
            "  - `02-金钱往来与转账红包总账.md` / `02-金钱往来明细.csv`：跨年全部转账、红包与微信支付商户通知专题总账。",
            "  - `06-微信收藏与朋友圈归档.md`：微信收藏夹与本地缓存朋友圈归档。",
            "  - `03-合并转发聊天记录全展开.md`、`04-微信本地文件与资料正文索引.md` 与 `catalog/`：专题参考索引与底层台账。",
            f"- **隐私过滤**：PII 脱敏=`{redact_flag}` | 自动过滤公众号=`{bool(cfg.get('ignore_official_accounts', True))}` | 屏蔽联系人=`{excluded_c}` | 屏蔽群=`{excluded_g}` | 群白名单=`{include_g}`",
            "",
        ]
    )


def fetch_rolling_messages(
    tl: TimelineReader,
    *,
    since_ts: int,
    redact_pii: bool,
    max_pages: int = 200,
) -> List[Dict[str, Any]]:
    collected: List[Dict[str, Any]] = []
    cursor: Optional[str] = None
    for _ in range(max_pages):
        res = tl.query_timeline(
            since=since_ts,
            limit=500,
            cursor=cursor,
            order="asc",
            session_type="all",
            redact=redact_pii,
        )
        batch = list(res.get("messages") or [])
        collected.extend(batch)
        if not res.get("has_more"):
            if res.get("meta", {}).get("truncated"):
                raise RuntimeError("Incomplete timeline; refusing to overwrite daily files")
            return collected
        if not res.get("next_cursor") or res["next_cursor"] == cursor:
            raise RuntimeError("Timeline pagination stalled")
        cursor = str(res["next_cursor"])
    raise RuntimeError("Timeline page limit reached; daily files unchanged")


def prune_local_daily(daily_dir: Path, retention_days: int, now_dt: datetime) -> None:
    if not daily_dir.is_dir():
        return
    cutoff = (now_dt - timedelta(days=retention_days)).strftime("%Y-%m-%d")
    for p in daily_dir.glob("*.md"):
        if len(p.stem) == 10 and p.stem < cutoff:
            try:
                p.unlink()
            except OSError:
                pass


def run_self_test() -> int:
    """Verify XML formatting, redaction, self-detection, and Markdown rendering."""
    now_dt = datetime(2026, 12, 8, 9, 30, 0, tzinfo=TZ_SH)
    now_ts = int(now_dt.timestamp())
    cfg = {
        "rolling_hours": 48,
        "unread_max_age_days": 14,
        "redact_pii": True,
        "excluded_contacts": ["微信支付"],
        "excluded_groups": [],
        "include_only_groups": [],
        "priority_keywords": ["@", "明天", "周", "点", "确认", "合同"],
        "max_messages_per_dm": 40,
        "max_messages_per_group": 60,
        "max_rolling_chars": 90000,
    }
    raw_msgs = [
        {
            "session": "wxid_alice",
            "session_display_name": "Alice",
            "is_group": False,
            "local_id": 1,
            "type": 1,
            "create_time": now_ts - 3600,
            "sender": "Alice",
            "sender_wxid": "wxid_alice",
            "status": 3,
            "content": "明天下午3点把合同发我确认下，我的手机 13800138000，验证码 654321",
        },
        {
            "session": "wxid_bob",
            "session_display_name": "Bob",
            "is_group": False,
            "local_id": 2,
            "type": 1,
            "create_time": now_ts - 1800,
            "sender": "我",
            "sender_wxid": "wxid_demo_owner",
            "status": 2,
            "content": "好的，周五上午10点会议室见，密码 admin1234",
        },
        {
            "session": "12345@chatroom",
            "session_display_name": "产品研发群",
            "is_group": True,
            "local_id": 3,
            "type": 1,
            "create_time": now_ts - 600,
            "sender": "PM老张",
            "sender_wxid": "wxid_pm",
            "status": 3,
            "content": "wxid_pm:\n@全体成员 本周四18:00前提交版本，身份证 110101199001011234 不要填错",
        },
        {
            "session": "12345@chatroom",
            "session_display_name": "产品研发群",
            "is_group": True,
            "local_id": 4,
            "type": 3,
            "create_time": now_ts - 300,
            "sender": "PM老张",
            "sender_wxid": "wxid_pm",
            "status": 3,
            "content": 'wxid_pm:\n<msg><img aeskey="deadbeef1234" hdwidth="800" hdheight="600"/></msg>',
        },
        {
            "session": "wxid_alice",
            "session_display_name": "Alice",
            "is_group": False,
            "local_id": 5,
            "server_id": 999001,
            "type": 34,
            "create_time": now_ts - 240,
            "sender": "Alice",
            "sender_wxid": "wxid_alice",
            "status": 3,
            "content": "<msg><voicemsg voicelength=\"5200\"/></msg>",
        },
        {
            "session": "wxid_alice",
            "session_display_name": "Alice",
            "is_group": False,
            "local_id": 6,
            "type": 49,
            "sub_type": 6,
            "create_time": now_ts - 180,
            "sender": "Alice",
            "sender_wxid": "wxid_alice",
            "status": 3,
            "content": "<msg><appmsg><title>需求文档.pdf</title></appmsg></msg>",
        },
    ]
    msgs = [redact_message(m)[0] for m in raw_msgs]
    voice_map = {999001: "明天上午十点准时开会"}
    ocr_map = {"deadbeef123400000000000000000000": ("合同金额 50000 元", 800, 600, "media/images/2026-12/deadbeef.jpg")}
    file_map = {"需求文档.pdf": ("第一条：上线检查清单", "media/files/2026-12/需求文档.pdf")}
    msgs[3]["_img_keys"] = ["deadbeef123400000000000000000000"]
    unread = [
        {
            "username": "wxid_alice",
            "display_name": "Alice",
            "is_group": False,
            "unread_count": 1,
            "summary": "明天下午3点把合同发我确认下",
            "last_timestamp": now_ts - 3600,
            "last_time": format_ts(now_ts - 3600),
        }
    ]
    rolling_md = render_rolling_markdown(
        now_dt=now_dt,
        rolling_hours=48,
        messages=msgs,
        unread_sessions=unread,
        self_wxid="wxid_demo_owner_01",
        cfg=cfg,
        voice_map=voice_map,
        ocr_map=ocr_map,
        file_map=file_map,
    )
    daily_md = render_daily_markdown(
        now_dt.strftime("%Y-%m-%d"),
        msgs,
        self_wxid="wxid_demo_owner_01",
        redact_pii=True,
        voice_map=voice_map,
        ocr_map=ocr_map,
        file_map=file_map,
    )
    assert "13800138000" not in rolling_md
    assert "654321" not in rolling_md
    assert "admin1234" not in rolling_md
    assert "110101199001011234" not in rolling_md
    assert "aeskey" not in rolling_md
    assert "wxid_pm:" not in rolling_md
    assert "[图片 800x600]" in rolling_md
    assert "[语音转写] 明天上午十点准时开会" in rolling_md
    assert "[图片OCR] 合同金额 50000 元" in rolling_md
    assert "[原图: media/images/2026-12/deadbeef.jpg]" in rolling_md
    assert "[文件摘要] 第一条：上线检查清单" in rolling_md
    assert "[文件: media/files/2026-12/需求文档.pdf]" in rolling_md
    assert "[REDACTED_PHONE]" in rolling_md
    assert "[REDACTED_CODE]" in rolling_md
    assert "[REDACTED_SECRET]" in rolling_md
    assert "[REDACTED_ID]" in rolling_md
    assert "待我确认是否需回复" in rolling_md
    assert "我最后发言" in rolling_md
    assert "产品研发群" in daily_md
    print("SELF_TEST_OK")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync local WeChat 4.x logs to Google Drive.")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH)
    parser.add_argument("--dry-run", action="store_true", help="Render locally without uploading to Drive")
    parser.add_argument("--force", action="store_true", help="Force sync even if DB watermark is unchanged")
    parser.add_argument("--skip-sync", action="store_true", help="Skip wechat-mcp DB snapshot sync")
    parser.add_argument("--self-test", action="store_true", help="Run synthetic unit check and exit")
    parser.add_argument("--daily-from", type=datetime.fromisoformat, help="Rebuild daily files from YYYY-MM-DD (Shanghai)")
    args = parser.parse_args()

    if args.self_test:
        return run_self_test()

    sync_cfg = load_sync_config(args.config)
    mcp_cfg = load_config()
    if not mcp_cfg.keys_file.is_file():
        print(
            f"ERROR: Keys file not found at {mcp_cfg.keys_file}. "
            "Run `wechat-mcp keys --shadow-bootstrap` first.",
            file=sys.stderr,
        )
        return 2

    watermark = compute_source_watermark(mcp_cfg.db_dir)
    state: Dict[str, Any] = {}
    if STATE_PATH.is_file():
        try:
            state = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        except Exception:
            state = {}

    state_key = "last_dry_watermark" if args.dry_run else "last_live_watermark"
    if not args.daily_from and not args.force and state.get(state_key) == watermark and watermark:
        print(json.dumps({"status": "unchanged", "dry_run": args.dry_run}))
        return 0

    if not args.skip_sync:
        SyncManager(mcp_cfg).sync_all(force=args.force)

    base_policy = PrivacyPolicy.from_env_and_config(mcp_cfg)
    merged_policy = PrivacyPolicy(
        excluded_contacts=tuple(base_policy.excluded_contacts)
        + tuple(sync_cfg.get("excluded_contacts") or ()),
        excluded_groups=tuple(base_policy.excluded_groups)
        + tuple(sync_cfg.get("excluded_groups") or ()),
        excluded_tags=base_policy.excluded_tags,
    )

    now_dt = datetime.now(tz=TZ_SH)
    rolling_hours = int(sync_cfg.get("rolling_hours", 48))
    since_ts = int((now_dt - timedelta(hours=rolling_hours)).timestamp())
    midnight = now_dt.replace(hour=0, minute=0, second=0, microsecond=0)
    daily_start = first_daily_midnight(
        midnight, state.get("last_uploaded_at") if not args.dry_run else None,
        int(sync_cfg.get("daily_retention_days", 90)),
    )
    if args.daily_from:
        daily_start = min(daily_start, midnight.replace(year=args.daily_from.year, month=args.daily_from.month, day=args.daily_from.day))
    daily_ts = int(daily_start.timestamp())
    redact_pii = bool(sync_cfg.get("redact_pii", True))
    ignore_officials = bool(sync_cfg.get("ignore_official_accounts", True))
    official_set = load_official_usernames(mcp_cfg.decrypted_dir / "contact/contact.db") if ignore_officials else set()

    reader = HistoryReader(mcp_cfg.decrypted_dir)
    try:
        raw_unread = reader.list_chats(limit=500, unread_only=True)
        unread_sessions = merged_policy.filter_sessions(raw_unread)
        tl = TimelineReader(reader, privacy_policy=merged_policy)
        messages = fetch_rolling_messages(tl, since_ts=min(since_ts, daily_ts), redact_pii=redact_pii)
    finally:
        reader.shards.close()

    if ignore_officials:
        unread_sessions = [
            s
            for s in unread_sessions
            if not is_official_or_system_session(
                str(s.get("username") or ""),
                is_group=bool(s.get("is_group")),
                official_set=official_set,
            )
        ]
        messages = [
            m
            for m in messages
            if not is_official_or_system_session(
                str(m.get("session") or ""),
                is_group=bool(m.get("is_group")),
                official_set=official_set,
            )
        ]

    include_only_groups = list(sync_cfg.get("include_only_groups") or [])
    if include_only_groups:
        allowed = {x.strip().casefold() for x in include_only_groups if x and x.strip()}
        unread_sessions = [
            s
            for s in unread_sessions
            if not s.get("is_group")
            or str(s.get("display_name") or "").strip().casefold() in allowed
            or str(s.get("username") or "").strip().casefold() in allowed
        ]
        messages = filter_messages_by_allowlist(messages, include_only_groups)

    out_dir = Path(sync_cfg.get("local_staging_dir", str(paths.OUT_DIR_DEFAULT))).expanduser()
    daily_dir = out_dir / "daily"
    daily_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(out_dir, 0o700)
    os.chmod(daily_dir, 0o700)

    voice_map, ocr_map, file_map = load_enrichment_maps(CACHE_DB)
    daily_messages = [m for m in messages if daily_ts <= int(m["create_time"]) < int((midnight + timedelta(days=1)).timestamp())]
    if daily_ts < since_ts:
        attach_48h_image_keys([m for m in daily_messages if int(m["create_time"]) < since_ts], mcp_cfg.decrypted_dir)
        messages = [m for m in messages if int(m["create_time"]) >= since_ts]
    img_keys_48h = attach_48h_image_keys(messages, mcp_cfg.decrypted_dir)
    new_ocr_cnt = 0
    try:
        new_ocr_cnt = auto_ocr_recent_images(
            img_keys_48h,
            mcp_cfg=mcp_cfg,
            sync_cfg=sync_cfg,
            ocr_map=ocr_map,
            dry_run=args.dry_run,
        )
    except Exception:
        new_ocr_cnt = 0

    new_voice_cnt = 0
    try:
        new_voice_cnt = auto_transcribe_recent_voices(
            messages,
            voice_map=voice_map,
            dry_run=args.dry_run,
        )
    except Exception:
        new_voice_cnt = 0

    new_file_cnt = 0
    try:
        new_file_cnt = auto_cache_and_upload_recent_files(
            messages,
            mcp_cfg=mcp_cfg,
            sync_cfg=sync_cfg,
            file_map=file_map,
            dry_run=args.dry_run,
        )
    except Exception:
        new_file_cnt = 0

    rolling_md = render_rolling_markdown(
        now_dt=now_dt,
        rolling_hours=rolling_hours,
        messages=messages,
        unread_sessions=unread_sessions,
        self_wxid=mcp_cfg.wxid,
        cfg=sync_cfg,
        voice_map=voice_map,
        ocr_map=ocr_map,
        file_map=file_map,
    )
    rolling_path = out_dir / f"00-微信最新动态（近{rolling_hours}小时）.md"
    rolling_path.write_text(rolling_md, encoding="utf-8")
    os.chmod(rolling_path, 0o600)

    guide_path = out_dir / "01-AI读取说明与隐私配置.md"
    guide_path.write_text(render_guide_markdown(sync_cfg, now_dt), encoding="utf-8")
    os.chmod(guide_path, 0o600)

    by_date: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for m in daily_messages:
        by_date[format_date(int(m.get("create_time") or 0))].append(m)
    today_str = now_dt.strftime("%Y-%m-%d")
    by_date.setdefault(today_str, [])

    written_daily: List[str] = []
    for d_str, d_msgs in sorted(by_date.items()):
        dp = daily_dir / f"{d_str}.md"
        dp.write_text(
            render_daily_markdown(
                d_str,
                d_msgs,
                self_wxid=mcp_cfg.wxid,
                redact_pii=redact_pii,
                voice_map=voice_map,
                ocr_map=ocr_map,
                file_map=file_map,
            ),
            encoding="utf-8",
        )
        os.chmod(dp, 0o600)
        written_daily.append(dp.name)

    prune_local_daily(daily_dir, int(sync_cfg.get("daily_retention_days", 90)), now_dt)

    if not args.dry_run:
        remote = paths.resolve_rclone_target(str(sync_cfg["rclone_remote"]), ensure_local_dir=True)
        same_local_dir = (
            paths.is_local_rclone_target(str(sync_cfg["rclone_remote"]))
            and Path(remote).resolve() == out_dir.resolve()
        )
        if not same_local_dir:
            try:
                subprocess.run(
                    [RCLONE_BIN, "copy", str(out_dir), remote, "--checksum", "--transfers", "4", "--checkers", "4"],
                    check=True, capture_output=True, text=True,
                )
            except subprocess.CalledProcessError as exc:
                reason = next((code for code in ("invalid_grant", "rateLimitExceeded", "429", "403", "quotaExceeded")
                               if code in (exc.stderr or "")), "copy_failed")
                print(json.dumps({"status": "upload_failed", "at": now_dt.isoformat(), "reason": reason}), file=sys.stderr)
                return 1
        state["last_uploaded_at"] = now_dt.isoformat()

    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    state[state_key] = watermark
    state["last_run_at"] = now_dt.isoformat()
    state["message_count"] = len(messages)
    state["unread_count"] = len(unread_sessions)
    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.chmod(STATE_PATH, 0o600)

    print(
        json.dumps(
            {
                "status": "dry_run_ok" if args.dry_run else "uploaded",
                "messages": len(messages),
                "unread_sessions": len(unread_sessions),
                "new_ocr": new_ocr_cnt,
                "new_voices": new_voice_cnt,
                "new_files": new_file_cnt,
                "daily_files": written_daily,
                "out_dir": str(out_dir),
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
