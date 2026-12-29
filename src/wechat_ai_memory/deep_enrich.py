#!/usr/bin/env python3
"""Phase 1 Deep WeChat Enrichment:
- Financial ledger (transfers 2000, red packets 2001, WeChat Pay biz notifications)
- Unpacked merged forwards (sub_type 19)
- Full text extraction of all local msg/file documents (PDF/DOCX/DOC/XLSX/PPTX/HTML/TXT/ZIP)
- Complete multimedia/link/file/location/card/call/voice-video-image catalogs
- Favorites & Moments archive
All unredacted per user instruction, streaming low-RAM.
"""
from __future__ import annotations

from . import paths

import argparse
from collections import Counter, defaultdict
import csv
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
import xml.etree.ElementTree as ET
import zipfile

from wechat_mcp.config import load_config
from wechat_mcp.db.decompress import decompress_content
from wechat_mcp.db.favorites import FavoritesReader
from wechat_mcp.db.message_format import format_message_for_agent, strip_group_sender_prefix
from wechat_mcp.db.moments import MomentsReader
from wechat_mcp.db.reader import HistoryReader
from wechat_mcp.db.shards import md5_table

TZ_SH = timezone(timedelta(hours=8))
DEFAULT_SYNC_CFG = paths.DEFAULT_CONFIG_PATH
DEFAULT_WORK_DIR = paths.DATA_DIR / "tmp_enrich"
RCLONE_BIN = paths.RCLONE_BIN
PYMUPDF_BIN = paths.PYMUPDF_BIN
TEXTUTIL_BIN = paths.TEXTUTIL_BIN

_SHARD_RE = re.compile(r"message_([0-9]+)\.db")
_MSG_TBL_RE = re.compile(r"^Msg_[0-9a-fA-F]{32}$")
_AMOUNT_RE = re.compile(r"(?:[￥¥]|RMB\s*)?(\d+(?:,\d{3})*(?:\.\d{1,2})?)")

_PAY_SUBTYPE_LABELS = {
    "1": "发起转账",
    "3": "已收款",
    "4": "已退还",
    "7": "已过期",
    "8": "发起收款/转账",
    "9": "已收款/确认",
    "10": "已过期/退回",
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


def fmt_dt(ts: int) -> str:
    if ts <= 0:
        return ""
    return datetime.fromtimestamp(ts, tz=TZ_SH).strftime("%Y-%m-%d %H:%M:%S")


def fmt_ym(ts: int) -> str:
    if ts <= 0:
        return "unknown"
    return datetime.fromtimestamp(ts, tz=TZ_SH).strftime("%Y-%m")


def clean_line(s: Any, limit: int = 800) -> str:
    txt = re.sub(r"\s+", " ", str(s or "")).strip()
    if len(txt) > limit:
        return txt[:limit] + "…"
    return txt


def human_size(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KB"
    if n < 1024 * 1024 * 1024:
        return f"{n / (1024 * 1024):.2f} MB"
    return f"{n / (1024 * 1024 * 1024):.2f} GB"


def parse_xml_safe(raw: str) -> ET.Element | None:
    if not raw or "<" not in raw:
        return None
    idx = raw.find("<msg")
    if idx < 0:
        idx = raw.find("<")
    if idx < 0:
        return None
    snippet = raw[idx:]
    try:
        return ET.fromstring(snippet)
    except Exception:
        try:
            # Escape stray unescaped '&' outside XML entities
            fixed = re.sub(r"&(?!amp;|lt;|gt;|quot;|apos;|#\d+;|#x[0-9a-fA-F]+;)", "&amp;", snippet)
            return ET.fromstring(fixed)
        except Exception:
            return None


def parse_amount_yuan(feedesc: str) -> float | None:
    if not feedesc:
        return None
    m = _AMOUNT_RE.search(feedesc.replace(" ", ""))
    if not m:
        return None
    try:
        return float(m.group(1).replace(",", ""))
    except ValueError:
        return None


def is_self_msg(sender_wxid: str, sender_name: str, status: Any, self_wxid: str) -> bool:
    if status == 2:
        return True
    swx = (sender_wxid or "").strip().casefold()
    own = (self_wxid or "").strip().casefold()
    own_base = own.rsplit("_", 1)[0] if "_" in own else own
    if swx and (swx == own or (own_base and swx == own_base)):
        return True
    return (sender_name or "").strip().casefold() in {"我", "me", "self"}


def load_official_usernames(contact_db: Path) -> set[str]:
    officials: set[str] = set()
    if not contact_db.is_file():
        return officials
    conn = sqlite3.connect(f"file:{contact_db.resolve().as_posix()}?mode=ro", uri=True)
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(contact);").fetchall()}
        if "username" in cols and "verify_flag" in cols:
            for (uname,) in conn.execute(
                "SELECT username FROM contact WHERE verify_flag IS NOT NULL AND verify_flag != 0;"
            ).fetchall():
                if uname:
                    officials.add(str(uname))
    finally:
        conn.close()
    return officials


def is_official_or_system(uname: str, *, is_group: bool, official_set: set[str]) -> bool:
    if is_group:
        return False
    sid = (uname or "").strip()
    if not sid or sid in official_set or sid.isdigit():
        return True
    return sid.lower().startswith(_SYSTEM_USER_PREFIXES)


def build_table_meta(reader: HistoryReader) -> dict[str, dict[str, Any]]:
    reader.sender._ensure_loaded()
    contact_cache = dict(getattr(reader.sender, "_contact_cache", {}) or {})
    name2id_cache = dict(getattr(reader.sender, "_name2id_cache", {}) or {})
    meta: dict[str, dict[str, Any]] = {}

    def _reg(uname: str, disp_override: str = "") -> None:
        if not uname:
            return
        tname = uname if uname.startswith("Msg_") else md5_table(uname)
        if tname in meta:
            return
        info = contact_cache.get(uname, {})
        disp = disp_override or info.get("remark") or info.get("nick_name") or info.get("alias") or uname
        meta[tname] = {
            "username": uname,
            "display_name": str(disp),
            "is_group": uname.lower().endswith(("@chatroom", "@im.chatroom")),
        }

    for chat in reader.list_chats(limit=5000, offset=0):
        _reg(str(chat.get("username") or "").strip(), str(chat.get("display_name") or ""))
    for uname in contact_cache:
        _reg(uname)
    for mapping in name2id_cache.values():
        if isinstance(mapping, dict):
            for uname in mapping.values():
                if uname:
                    _reg(str(uname))
    return meta


def unpack_record_items(record_xml_str: str, depth: int = 0) -> list[str]:
    """Recursively unpack <recorditem> XML into readable lines."""
    if not record_xml_str or depth > 3:
        return []
    unescaped = html.unescape(record_xml_str).strip()
    idx = unescaped.find("<")
    if idx < 0:
        return []
    try:
        rec_root = ET.fromstring(unescaped[idx:])
    except Exception:
        return []

    lines: list[str] = []
    indent = "  " * depth
    for item in rec_root.findall(".//datalist/dataitem") or rec_root.findall(".//dataitem"):
        sname = (item.findtext("sourcename") or "未知").strip()
        stime = (item.findtext("sourcetime") or "").strip()
        dtype = (item.findtext("datatype") or item.attrib.get("datatype") or "").strip()
        dtitle = clean_line(item.findtext("datatitle") or "", 300)
        ddesc = clean_line(re.sub(r"<[^>]+>", " ", item.findtext("datadesc") or ""), 600)
        link = clean_line(item.findtext("link") or "", 300)
        nested = item.findtext("recordxml") or ""

        body_parts = []
        if dtitle and dtitle != ddesc:
            body_parts.append(dtitle)
        if ddesc:
            body_parts.append(ddesc)
        if link:
            body_parts.append(f"({link})")
        if not body_parts:
            dtype_map = {"2": "[图片]", "3": "[语音]", "4": "[视频]", "5": "[链接]", "6": "[位置]", "8": "[文件]", "17": "[聊天记录]"}
            body_parts.append(dtype_map.get(dtype, f"[媒体/附件 type={dtype or '?'}]"))

        ts_lbl = f"[{stime}] " if stime else ""
        lines.append(f"{indent}- {ts_lbl}**{sname}**: {' '.join(body_parts)}")
        if nested:
            lines.extend(unpack_record_items(nested, depth + 1))
    return lines


def parse_biz_pay_rows(decrypted_dir: Path) -> list[dict[str, Any]]:
    t_pay = md5_table("gh_3dfda90e39d6")
    rows_out: list[dict[str, Any]] = []
    for dbp in sorted((decrypted_dir / "message").glob("biz_message_*.db")):
        conn = sqlite3.connect(f"file:{dbp.resolve().as_posix()}?mode=ro", uri=True)
        try:
            if not conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (t_pay,)
            ).fetchone():
                continue
            cols = {r[1] for r in conn.execute(f'PRAGMA table_info("{t_pay}")').fetchall()}
            ct_col = "WCDB_CT_message_content" if "WCDB_CT_message_content" in cols else "NULL"
            for lid, ts, msg_c, comp_c, wc_ct in conn.execute(
                f'SELECT local_id, create_time, message_content, compress_content, {ct_col} FROM "{t_pay}" WHERE create_time > 946684800'
            ).fetchall():
                raw = decompress_content(msg_c, wc_ct, comp_c)
                root = parse_xml_safe(raw)
                title = ""
                desc = ""
                if root is not None:
                    title = clean_line(root.findtext(".//appmsg/title") or root.findtext(".//title") or "", 200)
                    desc = clean_line(
                        root.findtext(".//appmsg/des")
                        or root.findtext(".//digest")
                        or root.findtext(".//des")
                        or "",
                        400,
                    )
                    if not desc:
                        # Extract opitems / template lines
                        tpl_vals = [
                            clean_line(el.text, 120)
                            for el in root.findall(".//template_content//*")
                            if el.text and el.text.strip()
                        ]
                        if tpl_vals:
                            desc = " | ".join(tpl_vals[:10])
                if not title:
                    m_t = re.search(r"<title>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</title>", raw, re.DOTALL)
                    if m_t:
                        title = clean_line(re.sub(r"<[^>]+>", " ", m_t.group(1)), 200)
                if not desc:
                    m_d = re.search(r"<(?:des|digest)>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</(?:des|digest)>", raw, re.DOTALL)
                    if m_d:
                        desc = clean_line(re.sub(r"<[^>]+>", " ", m_d.group(1)), 400)
                if not title and not desc:
                    desc = clean_line(re.sub(r"<[^>]+>", " ", raw), 300)
                amt = parse_amount_yuan(f"{title} {desc}")
                rows_out.append(
                    {
                        "create_time": int(ts or 0),
                        "time": fmt_dt(int(ts or 0)),
                        "kind": "微信支付通知",
                        "session": "微信支付",
                        "direction": "支付通知",
                        "status": title or "支付凭证",
                        "amount_yuan": amt if amt is not None else "",
                        "feedesc": f"￥{amt:.2f}" if amt is not None else "",
                        "memo": desc,
                        "tx_id": f"bizpay_{lid}",
                    }
                )
        finally:
            conn.close()
    rows_out.sort(key=lambda r: r["create_time"])
    return rows_out


def scan_all_messages(
    *,
    decrypted_dir: Path,
    reader: HistoryReader,
    table_meta: dict[str, dict[str, Any]],
    official_set: set[str],
    self_wxid: str,
) -> dict[str, Any]:
    """Single streaming pass over message_0..7.db for financials, forwards, and multimedia catalogs."""
    msg_dir = decrypted_dir / "message"
    shard_files = sorted(
        [(int(m.group(1)), p) for p in msg_dir.glob("message_*.db") if (m := _SHARD_RE.fullmatch(p.name)) and not p.is_symlink()],
        key=lambda x: x[0],
    )

    financial_rows: list[dict[str, Any]] = []
    merged_forwards: list[dict[str, Any]] = []
    file_msgs: list[dict[str, Any]] = []
    link_msgs: list[dict[str, Any]] = []
    misc_msgs: list[dict[str, Any]] = []  # location (48), card (42), call (50)
    voice_stats_by_year: Counter[str] = Counter()
    image_stats_by_year: Counter[str] = Counter()
    video_stats_by_year: Counter[str] = Counter()
    voice_top_sessions: Counter[str] = Counter()

    for _, dbp in shard_files:
        shard_tag = dbp.name
        conn = sqlite3.connect(f"file:{dbp.resolve().as_posix()}?mode=ro", uri=True)
        try:
            tables = [
                r[0]
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Msg_%';").fetchall()
                if _MSG_TBL_RE.fullmatch(r[0])
            ]
            for tname in tables:
                meta = table_meta.get(tname) or {"username": tname, "display_name": tname, "is_group": False}
                uname = meta["username"]
                is_group = bool(meta["is_group"])
                sess_disp = clean_line(meta["display_name"] or uname, 120)
                is_official = is_official_or_system(uname, is_group=is_group, official_set=official_set)

                cols = {r[1] for r in conn.execute(f'PRAGMA table_info("{tname}");').fetchall()}
                ct_col = "WCDB_CT_message_content" if "WCDB_CT_message_content" in cols else "NULL"

                # Fast SQL filter: only fetch non-plain-text rows (local_type != 1)
                sql = (
                    f'SELECT local_id, local_type, real_sender_id, create_time, status, '
                    f'message_content, compress_content, {ct_col} '
                    f'FROM "{tname}" WHERE create_time > 946684800 AND local_type != 1;'
                )
                cur = conn.execute(sql)
                while True:
                    batch = cur.fetchmany(2000)
                    if not batch:
                        break
                    for lid, raw_type, rsid, ts_raw, status, msg_c, comp_c, wc_ct in batch:
                        ts = int(ts_raw or 0)
                        yr = datetime.fromtimestamp(ts, tz=TZ_SH).strftime("%Y")
                        rt = int(raw_type or 0)
                        bt = rt & 0xFFFFFFFF if rt > 0xFFFFFFFF else rt
                        st = (rt >> 32) & 0xFFFFFFFF if rt > 0xFFFFFFFF else 0

                        if bt == 34:
                            if not is_official:
                                voice_stats_by_year[yr] += 1
                                voice_top_sessions[f"[{'群' if is_group else '私'}] {sess_disp}"] += 1
                            continue
                        if bt == 3:
                            if not is_official:
                                image_stats_by_year[yr] += 1
                            continue
                        if bt == 43:
                            if not is_official:
                                video_stats_by_year[yr] += 1
                            continue

                        if bt not in (49, 48, 42, 50):
                            continue
                        if bt == 49 and st not in (4, 5, 6, 19, 33, 36, 51, 2000, 2001):
                            continue
                        # Skip official spam for non-financial links/files, NEVER skip financials
                        if is_official and st not in (2000, 2001):
                            continue

                        sender_wxid, sender_name = reader.sender.resolve(shard_tag, int(rsid or 0))
                        mine = is_self_msg(sender_wxid, sender_name, status, self_wxid)
                        sender_lbl = "我" if mine else (sess_disp if not is_group else clean_line(sender_name or sender_wxid, 80))

                        raw_decompressed = decompress_content(msg_c, wc_ct, comp_c)
                        body = strip_group_sender_prefix(raw_decompressed, sender_wxid=sender_wxid or None)

                        if bt in (48, 42, 50):
                            fmt = format_message_for_agent(body, bt, st, sender_wxid=sender_wxid or None, max_chars=300)
                            misc_msgs.append(
                                {
                                    "ts": ts,
                                    "time": fmt_dt(ts),
                                    "bt": bt,
                                    "session": sess_disp,
                                    "sender": sender_lbl,
                                    "text": clean_line(fmt.get("text") or "", 300),
                                }
                            )
                            continue

                        root = parse_xml_safe(body)
                        if st == 2000:
                            ps = (root.findtext(".//wcpayinfo/paysubtype") or "").strip() if root is not None else ""
                            feedesc = clean_line(root.findtext(".//wcpayinfo/feedesc") or "", 60) if root is not None else ""
                            memo = clean_line(root.findtext(".//wcpayinfo/pay_memo") or "", 200) if root is not None else ""
                            tx_id = clean_line(
                                (root.findtext(".//wcpayinfo/transferid") or root.findtext(".//wcpayinfo/transcationid") or ""),
                                80,
                            ) if root is not None else ""
                            amt = parse_amount_yuan(feedesc)
                            financial_rows.append(
                                {
                                    "create_time": ts,
                                    "time": fmt_dt(ts),
                                    "kind": "微信转账",
                                    "session": sess_disp,
                                    "direction": "我发出" if mine else "对方发出",
                                    "status": _PAY_SUBTYPE_LABELS.get(ps, f"状态{ps or '?'}"),
                                    "amount_yuan": amt if amt is not None else "",
                                    "feedesc": feedesc,
                                    "memo": memo,
                                    "tx_id": tx_id or f"xfer_{lid}",
                                }
                            )
                        elif st == 2001:
                            rtitle = clean_line(
                                (
                                    root.findtext(".//wcpayinfo/sendertitle")
                                    or root.findtext(".//wcpayinfo/receivertitle")
                                    or root.findtext(".//appmsg/title")
                                    or ""
                                ),
                                120,
                            ) if root is not None else ""
                            rdesc = clean_line(root.findtext(".//wcpayinfo/scenetext") or root.findtext(".//wcpayinfo/senderdes") or "", 120) if root is not None else ""
                            pid = clean_line(root.findtext(".//wcpayinfo/paymsgid") or "", 80) if root is not None else ""
                            financial_rows.append(
                                {
                                    "create_time": ts,
                                    "time": fmt_dt(ts),
                                    "kind": "微信红包",
                                    "session": sess_disp,
                                    "direction": "我发出" if mine else "对方发出",
                                    "status": rdesc or "红包",
                                    "amount_yuan": "",
                                    "feedesc": "",
                                    "memo": rtitle,
                                    "tx_id": pid or f"rp_{lid}",
                                }
                            )
                        elif st == 19:
                            title = clean_line(root.findtext(".//appmsg/title") or "聊天记录", 200) if root is not None else "聊天记录"
                            rec_raw = (root.findtext(".//appmsg/recorditem") or root.findtext(".//recorditem") or "") if root is not None else ""
                            unpacked = unpack_record_items(rec_raw)
                            if not unpacked and root is not None:
                                des = clean_line(root.findtext(".//appmsg/des") or "", 400)
                                if des:
                                    unpacked = [f"- {des}"]
                            merged_forwards.append(
                                {
                                    "ts": ts,
                                    "time": fmt_dt(ts),
                                    "session": sess_disp,
                                    "sender": sender_lbl,
                                    "title": title,
                                    "items": unpacked,
                                }
                            )
                        elif st == 6:
                            fname = clean_line(
                                (root.findtext(".//appmsg/title") or root.findtext(".//appattach/title") or "未命名文件"),
                                200,
                            ) if root is not None else "未命名文件"
                            fsize = 0
                            if root is not None:
                                try:
                                    fsize = int((root.findtext(".//appattach/totallen") or "0").strip() or 0)
                                except ValueError:
                                    fsize = 0
                            ext = Path(fname).suffix.lower() or (
                                "." + clean_line(root.findtext(".//appattach/fileext") or "", 20).lstrip(".")
                                if root is not None and root.findtext(".//appattach/fileext")
                                else ""
                            )
                            file_msgs.append(
                                {
                                    "ts": ts,
                                    "time": fmt_dt(ts),
                                    "session": sess_disp,
                                    "sender": sender_lbl,
                                    "filename": fname,
                                    "size": fsize,
                                    "ext": ext or "(未知)",
                                }
                            )
                        elif st in (4, 5, 33, 36, 51):
                            fmt = format_message_for_agent(body, bt, st, sender_wxid=sender_wxid or None, max_chars=400)
                            link_msgs.append(
                                {
                                    "ts": ts,
                                    "time": fmt_dt(ts),
                                    "sub_type": st,
                                    "session": sess_disp,
                                    "sender": sender_lbl,
                                    "text": clean_line(fmt.get("text") or "", 400),
                                }
                            )
        finally:
            conn.close()

    return {
        "financial_rows": financial_rows,
        "merged_forwards": merged_forwards,
        "file_msgs": file_msgs,
        "link_msgs": link_msgs,
        "misc_msgs": misc_msgs,
        "voice_stats_by_year": voice_stats_by_year,
        "image_stats_by_year": image_stats_by_year,
        "video_stats_by_year": video_stats_by_year,
        "voice_top_sessions": voice_top_sessions,
    }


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
                    # Extract numeric/inline cells
                    vals = [el.text.strip() for el in root.iter() if el.tag.endswith(("}v", "}t")) and el.text and el.text.strip()]
                    if vals:
                        texts.append(f"[{Path(t).stem}] " + " | ".join(vals[:400]))
                else:
                    vals = [el.text for el in root.iter() if el.text and el.text.strip()]
                    if vals:
                        texts.append(" ".join(vals))
            except Exception:
                continue
    return "\n".join(texts)


def extract_single_local_file(path: Path, max_chars: int = 12000) -> tuple[str, str]:
    ext = path.suffix.lower()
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
                txt = Path(out_p).read_text(encoding="utf-8", errors="replace").strip()
            finally:
                if Path(out_p).exists():
                    Path(out_p).unlink()
            return ("extracted" if txt else "empty_or_scanned_pdf"), txt[:max_chars]

        if ext in (".docx", ".pptx", ".xlsx"):
            txt = extract_office_xml_text(path, ext).strip()
            return ("extracted" if txt else "empty_office"), txt[:max_chars]

        if ext in (".doc", ".rtf", ".html", ".htm"):
            p = subprocess.run(
                [TEXTUTIL_BIN, "-convert", "txt", "-stdout", str(path)],
                check=True,
                capture_output=True,
                timeout=15,
            )
            txt = p.stdout.decode("utf-8", errors="replace").strip()
            return ("extracted" if txt else "empty_textutil"), txt[:max_chars]

        if ext in (".txt", ".md", ".csv", ".json", ".log", ".xml", ".yaml", ".yml"):
            raw = path.read_bytes()[: max_chars * 4]
            for enc in ("utf-8", "gb18030", "utf-16"):
                try:
                    txt = raw.decode(enc).strip()
                    return "extracted", txt[:max_chars]
                except UnicodeDecodeError:
                    continue
            return "extracted_lossy", raw.decode("utf-8", errors="replace")[:max_chars]

        if ext == ".zip":
            with zipfile.ZipFile(path, "r") as zf:
                names = zf.namelist()
            return "zip_listing", f"压缩包内含 {len(names)} 项: " + ", ".join(names[:40])

        return f"binary_{ext.lstrip('.') or 'unknown'}", ""
    except subprocess.TimeoutExpired:
        return "timeout_15s", ""
    except Exception as exc:
        return f"error_{type(exc).__name__}", ""


def write_financial_outputs(
    out_dir: Path,
    chat_fin: list[dict[str, Any]],
    biz_fin: list[dict[str, Any]],
) -> dict[str, Any]:
    all_rows = sorted(chat_fin + biz_fin, key=lambda r: r["create_time"])
    csv_path = out_dir / "02-金钱往来明细.csv"
    with csv_path.open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["时间", "类别", "会话/来源", "方向", "状态/标题", "金额(元)", "原始金额描述", "备注/摘要", "交易/消息ID"])
        for r in all_rows:
            w.writerow([
                r["time"],
                r["kind"],
                r["session"],
                r["direction"],
                r["status"],
                r["amount_yuan"],
                r["feedesc"],
                r["memo"],
                r["tx_id"],
            ])
    os.chmod(csv_path, 0o600)

    # Summary stats
    xfer_rows = [r for r in chat_fin if r["kind"] == "微信转账"]
    rp_rows = [r for r in chat_fin if r["kind"] == "微信红包"]
    settled = [r for r in xfer_rows if r["status"] in ("已收款", "已收款/确认") and isinstance(r["amount_yuan"], float)]
    initiated = [r for r in xfer_rows if r["status"] in ("发起转账", "发起收款/转账") and isinstance(r["amount_yuan"], float)]
    refunded = [r for r in xfer_rows if r["status"] in ("已退还", "已过期", "已过期/退回") and isinstance(r["amount_yuan"], float)]

    by_year_settled: dict[str, dict[str, float]] = defaultdict(lambda: {"in": 0.0, "out": 0.0, "cnt": 0})
    by_counterparty: dict[str, dict[str, float]] = defaultdict(lambda: {"in": 0.0, "out": 0.0, "cnt": 0})
    for r in settled:
        yr = r["time"][:4]
        amt = float(r["amount_yuan"])
        by_year_settled[yr]["cnt"] += 1
        by_counterparty[r["session"]]["cnt"] += 1
        if r["direction"] == "对方发出":
            by_year_settled[yr]["in"] += amt
            by_counterparty[r["session"]]["in"] += amt
        else:
            by_year_settled[yr]["out"] += amt
            by_counterparty[r["session"]]["out"] += amt

    lines = [
        "# 微信金钱往来与转账红包总账",
        "",
        f"- **记录总计**：`{len(all_rows):,}` 条（聊天转账 `{len(xfer_rows):,}` 条、红包 `{len(rp_rows):,}` 条、微信支付商户通知 `{len(biz_fin):,}` 条；完整明细表见同目录 `02-金钱往来明细.csv`）",
        f"- **已落袋/已收款转账（`paysubtype=3/9`，共 `{len(settled):,}` 笔）**：累计金额 `￥{sum(r['amount_yuan'] for r in settled):,.2f}`（注：单独统计已收款笔数，避免与发起转账卡片重复累加）",
        f"- **发起转账卡片（`paysubtype=1/8`，共 `{len(initiated):,}` 笔）**：票面合计 `￥{sum(r['amount_yuan'] for r in initiated):,.2f}`",
        f"- **已退还/过期转账（`paysubtype=4/7/10`，共 `{len(refunded):,}` 笔）**：合计 `￥{sum(r['amount_yuan'] for r in refunded):,.2f}`",
        "",
        "## 一、按年份已收款转账统计",
        "",
        "| 年份 | 笔数 | 我发出（或对方收款）| 对方发出（我方相关） |",
        "|---|---:|---:|---:|",
    ]
    for yr in sorted(by_year_settled.keys(), reverse=True):
        d = by_year_settled[yr]
        lines.append(f"| {yr} | {int(d['cnt'])} | ￥{d['out']:,.2f} | ￥{d['in']:,.2f} |")

    lines.extend([
        "",
        "## 二、高频转账对象 Top 30（按已收款金额排序）",
        "",
        "| 会话对象 | 笔数 | 发出金额 | 对方发出金额 | 合计 |",
        "|---|---:|---:|---:|---:|",
    ])
    for sess, d in sorted(by_counterparty.items(), key=lambda x: -(x[1]["in"] + x[1]["out"]))[:30]:
        tot = d["in"] + d["out"]
        lines.append(f"| {sess} | {int(d['cnt'])} | ￥{d['out']:,.2f} | ￥{d['in']:,.2f} | ￥{tot:,.2f} |")

    lines.extend(["", "## 三、全部转账流水（按时间倒序）", ""])
    for r in reversed(xfer_rows):
        memo_s = f" · 备注:{r['memo']}" if r["memo"] else ""
        lines.append(f"- `{r['time']}` [{r['session']}] {r['direction']} **{r['feedesc'] or '-'}** ({r['status']}{memo_s})")

    lines.extend(["", "## 四、微信支付商户/账单通知（`biz_message` 归档）", ""])
    for r in reversed(biz_fin):
        lines.append(f"- `{r['time']}` **{r['status']}**: {r['memo']}")

    lines.extend(["", "## 五、微信红包记录（按时间倒序，最近 1,000 条；全量见 CSV）", ""])
    for r in reversed(rp_rows[-1000:]):
        lines.append(f"- `{r['time']}` [{r['session']}] {r['direction']} **{r['memo'] or '红包'}** ({r['status']})")
    lines.append("")

    md_path = out_dir / "02-金钱往来与转账红包总账.md"
    md_path.write_text("\n".join(lines), encoding="utf-8")
    os.chmod(md_path, 0o600)
    return {
        "total_rows": len(all_rows),
        "transfers": len(xfer_rows),
        "red_packets": len(rp_rows),
        "biz_pay": len(biz_fin),
        "settled_count": len(settled),
    }


def write_merged_forwards(out_dir: Path, forwards: list[dict[str, Any]]) -> int:
    forwards_sorted = sorted(forwards, key=lambda x: x["ts"], reverse=True)
    lines = [
        "# 微信合并转发聊天记录全展开",
        "",
        f"- **合并转发总计**：`{len(forwards_sorted):,}` 条（已将嵌套 `<recorditem>` 逐条展开）",
        "",
    ]
    for fw in forwards_sorted:
        lines.append(f"## `{fw['time']}` [{fw['session']}] {fw['sender']} — {fw['title']}")
        if fw["items"]:
            lines.extend(fw["items"])
        else:
            lines.append("- _无内嵌文本记录_")
        lines.append("")
    p = out_dir / "03-合并转发聊天记录全展开.md"
    p.write_text("\n".join(lines), encoding="utf-8")
    os.chmod(p, 0o600)
    return len(forwards_sorted)


def write_local_files_index(out_dir: Path, msg_file_dir: Path) -> dict[str, int]:
    all_files = sorted([p for p in msg_file_dir.rglob("*") if p.is_file()], key=lambda p: p.stat().st_mtime, reverse=True)
    rows: list[tuple[Path, str, int, str, str, str]] = []
    status_cnt: Counter[str] = Counter()
    for p in all_files:
        st = p.stat()
        mtime_s = fmt_dt(int(st.st_mtime))
        status, txt = extract_single_local_file(p)
        status_cnt[status] += 1
        rows.append((p, p.relative_to(msg_file_dir).as_posix(), st.st_size, mtime_s, status, txt))

    lines = [
        "# 微信本地文件与资料正文索引（`msg/file`）",
        "",
        f"- **本地文件总数**：`{len(rows)}` 份（总大小 `{human_size(sum(r[2] for r in rows))}`）",
        f"- **提取状态统计**：`{dict(status_cnt)}`",
        "",
        "## 一、全部文件目录清单",
        "",
        "| 修改时间 | 文件名 | 大小 | 解析状态 | 本地相对路径 |",
        "|---|---|---:|---|---|",
    ]
    for p, rel, sz, mtime_s, status, _ in rows:
        lines.append(f"| {mtime_s} | {p.name} | {human_size(sz)} | {status} | `{rel}` |")

    lines.extend(["", "## 二、可解析文档正文内容（每份上限 12,000 字）", ""])
    for p, rel, sz, mtime_s, status, txt in rows:
        if not txt:
            continue
        lines.append(f"### {p.name}（`{mtime_s}` · {human_size(sz)} · {status}）")
        lines.append("")
        lines.append("```text")
        lines.append(txt)
        lines.append("```")
        lines.append("")

    out_p = out_dir / "04-微信本地文件与资料正文索引.md"
    out_p.write_text("\n".join(lines), encoding="utf-8")
    os.chmod(out_p, 0o600)
    return {"files": len(rows), "extracted_with_text": sum(1 for r in rows if r[5])}


def write_catalogs(out_dir: Path, scan: dict[str, Any], media_counts: dict[str, int]) -> None:
    cat_dir = out_dir / "catalog"
    cat_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(cat_dir, 0o700)

    # 1. File send records
    files_sorted = sorted(scan["file_msgs"], key=lambda x: x["ts"], reverse=True)
    f_lines = [
        "# 聊天文件发送记录台账",
        "",
        f"- **文件消息总数**：`{len(files_sorted):,}` 条",
        "",
    ]
    for it in files_sorted:
        sz_s = f" ({human_size(it['size'])})" if it["size"] > 0 else ""
        f_lines.append(f"- `{it['time']}` [{it['session']}] **{it['sender']}**: {it['filename']}{sz_s}")
    (cat_dir / "01-聊天文件发送记录.md").write_text("\n".join(f_lines) + "\n", encoding="utf-8")
    os.chmod(cat_dir / "01-聊天文件发送记录.md", 0o600)

    # 2. Links, articles, Channels, mini-programs
    links_sorted = sorted(scan["link_msgs"], key=lambda x: x["ts"], reverse=True)
    l_lines = [
        "# 分享链接、文章、视频号与小程序汇总",
        "",
        f"- **分享记录总数**：`{len(links_sorted):,}` 条",
        "",
    ]
    for it in links_sorted:
        l_lines.append(f"- `{it['time']}` [{it['session']}] **{it['sender']}**: {it['text']}")
    (cat_dir / "02-分享链接与文章汇总.md").write_text("\n".join(l_lines) + "\n", encoding="utf-8")
    os.chmod(cat_dir / "02-分享链接与文章汇总.md", 0o600)

    # 3. Location, contact card, voice/video calls
    misc_sorted = sorted(scan["misc_msgs"], key=lambda x: x["ts"], reverse=True)
    m_lines = [
        "# 位置共享、名片与音视频通话记录",
        "",
        f"- **记录总数**：`{len(misc_sorted):,}` 条",
        "",
    ]
    for it in misc_sorted:
        m_lines.append(f"- `{it['time']}` [{it['session']}] **{it['sender']}**: {it['text']}")
    (cat_dir / "03-位置名片与通话记录.md").write_text("\n".join(m_lines) + "\n", encoding="utf-8")
    os.chmod(cat_dir / "03-位置名片与通话记录.md", 0o600)

    # 4. Multimedia (voice/image/video) inventory for Phase 2
    v_years = scan["voice_stats_by_year"]
    i_years = scan["image_stats_by_year"]
    vid_years = scan["video_stats_by_year"]
    all_yrs = sorted(set(v_years) | set(i_years) | set(vid_years), reverse=True)
    mv_lines = [
        "# 语音、图片与视频多媒体存量台账（二阶段转写/OCR基线）",
        "",
        f"- **语音消息**：`{sum(v_years.values()):,}` 条（本机 `media_0/1.db` 已存 SILK v3 音频实体 `{media_counts.get('voice_blobs', 0):,}` 条，共 `{human_size(media_counts.get('voice_bytes', 0))}`）",
        f"- **图片消息**：`{sum(i_years.values()):,}` 条（本机 `msg/attach` 占用约 2.3 GB）",
        f"- **视频消息**：`{sum(vid_years.values()):,}` 条（本机 `msg/video` 占用约 896 MB）",
        "",
        "| 年份 | 语音消息 | 图片消息 | 视频消息 |",
        "|---|---:|---:|---:|",
    ]
    for y in all_yrs:
        mv_lines.append(f"| {y} | {v_years.get(y, 0):,} | {i_years.get(y, 0):,} | {vid_years.get(y, 0):,} |")
    mv_lines.extend(["", "## 语音消息 Top 30 会话", ""])
    for s_lbl, cnt in scan["voice_top_sessions"].most_common(30):
        mv_lines.append(f"- {s_lbl}: {cnt:,} 条")
    (cat_dir / "04-语音图片视频存量台账.md").write_text("\n".join(mv_lines) + "\n", encoding="utf-8")
    os.chmod(cat_dir / "04-语音图片视频存量台账.md", 0o600)


def write_favorites_and_moments(out_dir: Path, decrypted_dir: Path) -> dict[str, int]:
    fr = FavoritesReader(decrypted_dir / "favorite/favorite.db")
    favs = list(fr.iter_all()) if fr.available() else []

    mr = MomentsReader(decrypted_dir)
    all_posts: list[dict[str, Any]] = []
    offset = 0
    while True:
        res = mr.posts(limit=200, offset=offset)
        batch = list(res.get("posts") or [])
        all_posts.extend(batch)
        if not res.get("has_more") or not batch:
            break
        offset += len(batch)

    lines = [
        "# 微信收藏与朋友圈归档",
        "",
        f"- **微信收藏总数**：`{len(favs)}` 条",
        f"- **本地缓存朋友圈总数**：`{len(all_posts)}` 条",
        "",
        "## 一、微信收藏全量记录",
        "",
    ]
    for f in favs:
        ts_s = fmt_dt(int(f.get("update_time") or 0))
        ftype = f.get("type_name") or f.get("type") or "unknown"
        title = clean_line(f.get("title") or f.get("description") or f.get("text") or "[无标题]", 200)
        url = clean_line(f.get("url") or "", 300)
        src = clean_line(f.get("from_name") or f.get("chat_name") or f.get("source") or "", 100)
        tags = ",".join(f.get("tags") or [])
        extra = []
        if src:
            extra.append(f"来源:{src}")
        if tags:
            extra.append(f"标签:{tags}")
        if url:
            extra.append(url)
        extra_s = f" ({' | '.join(extra)})" if extra else ""
        lines.append(f"- `{ts_s}` [{ftype}] **{title}**{extra_s}")
        desc = clean_line(f.get("description") or "", 400)
        if desc and desc != title:
            lines.append(f"  - 摘要: {desc}")

    lines.extend(["", "## 二、朋友圈本地缓存记录", ""])
    for p in all_posts:
        ts_s = fmt_dt(int(p.get("create_time") or 0))
        who = clean_line(p.get("nickname") or p.get("user_name") or "未知", 80)
        txt = clean_line(p.get("text") or "[无文字/纯媒体]", 400)
        media_cnt = len(p.get("media") or [])
        m_s = f" [含 {media_cnt} 个媒体]" if media_cnt else ""
        lines.append(f"- `{ts_s}` **{who}**{m_s}: {txt}")

    out_p = out_dir / "06-微信收藏与朋友圈归档.md"
    out_p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.chmod(out_p, 0o600)
    return {"favorites": len(favs), "moments": len(all_posts)}


def count_voice_blobs(decrypted_dir: Path) -> dict[str, int]:
    cnt = 0
    total_b = 0
    for name in ("media_0.db", "media_1.db"):
        p = decrypted_dir / "message" / name
        if not p.is_file():
            continue
        c = sqlite3.connect(f"file:{p.resolve().as_posix()}?mode=ro", uri=True)
        try:
            row = c.execute("SELECT COUNT(*), COALESCE(SUM(LENGTH(voice_data)), 0) FROM VoiceInfo").fetchone()
            cnt += int(row[0] or 0)
            total_b += int(row[1] or 0)
        except sqlite3.Error:
            pass
        finally:
            c.close()
    return {"voice_blobs": cnt, "voice_bytes": total_b}


def main() -> int:
    parser = argparse.ArgumentParser(description="Deep enrichment export for WeChat 4.x data.")
    parser.add_argument("--config", type=Path, default=DEFAULT_SYNC_CFG)
    parser.add_argument("--work-dir", type=Path, default=DEFAULT_WORK_DIR)
    parser.add_argument("--upload", action="store_true", help="Upload deliverables to Google Drive")
    args = parser.parse_args()

    sync_cfg = json.loads(args.config.read_text(encoding="utf-8"))
    mcp_cfg = load_config()
    work_dir = args.work_dir.expanduser()
    if work_dir.exists():
        shutil.rmtree(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(work_dir, 0o700)

    official_set = load_official_usernames(mcp_cfg.decrypted_dir / "contact/contact.db")
    reader = HistoryReader(mcp_cfg.decrypted_dir)
    try:
        table_meta = build_table_meta(reader)
        scan = scan_all_messages(
            decrypted_dir=mcp_cfg.decrypted_dir,
            reader=reader,
            table_meta=table_meta,
            official_set=official_set,
            self_wxid=mcp_cfg.wxid,
        )
    finally:
        reader.shards.close()

    biz_fin = parse_biz_pay_rows(mcp_cfg.decrypted_dir)
    fin_stats = write_financial_outputs(work_dir, scan["financial_rows"], biz_fin)
    fw_cnt = write_merged_forwards(work_dir, scan["merged_forwards"])

    msg_file_dir = mcp_cfg.wechat_base_dir / "msg" / "file"
    file_stats = write_local_files_index(work_dir, msg_file_dir) if msg_file_dir.is_dir() else {"files": 0, "extracted_with_text": 0}

    media_counts = count_voice_blobs(mcp_cfg.decrypted_dir)
    write_catalogs(work_dir, scan, media_counts)
    fav_mom_stats = write_favorites_and_moments(work_dir, mcp_cfg.decrypted_dir)

    if args.upload:
        remote = paths.resolve_rclone_target(str(sync_cfg["rclone_remote"]), ensure_local_dir=True)
        subprocess.run(
            [RCLONE_BIN, "copy", "--checksum", str(work_dir), remote, "--transfers", "6", "--checkers", "8"],
            check=True,
            capture_output=True,
            text=True,
        )
        subprocess.run(
            [RCLONE_BIN, "check", str(work_dir), remote, "--one-way", "--checkers", "4", "--fast-list"],
            check=True, capture_output=True, text=True,
        )

    out_files = [p for p in work_dir.rglob("*") if p.is_file()]
    print(
        json.dumps(
            {
                "financial": fin_stats,
                "merged_forwards": fw_cnt,
                "local_files": file_stats,
                "catalog": {
                    "file_msgs": len(scan["file_msgs"]),
                    "link_msgs": len(scan["link_msgs"]),
                    "misc_msgs": len(scan["misc_msgs"]),
                    "voice_msgs": sum(scan["voice_stats_by_year"].values()),
                    "image_msgs": sum(scan["image_stats_by_year"].values()),
                    "video_msgs": sum(scan["video_stats_by_year"].values()),
                    **media_counts,
                },
                "favorites_moments": fav_mom_stats,
                "output_files": len(out_files),
                "output_bytes": sum(p.stat().st_size for p in out_files),
                "uploaded": bool(args.upload),
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
