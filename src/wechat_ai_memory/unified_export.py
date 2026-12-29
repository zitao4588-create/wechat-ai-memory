#!/usr/bin/env python3
"""Unified Context-First Dual-View WeChat Exporter:
Embeds voice transcripts, image OCR + paths, file excerpts + paths, transfers, red packets,
and unpacked merged-forwards directly inline in:
  1) archive/YYYY/YYYY-MM.md  (chronological monthly timeline)
  2) chats/<session>.md       (continuous per-contact / per-group conversation context)
All streaming and low-RAM (< 200 MB).
"""
from __future__ import annotations

from . import paths

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
import hashlib
import html
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import xml.etree.ElementTree as ET

from wechat_mcp.config import load_config
from wechat_mcp.db.decompress import decompress_content
from wechat_mcp.db.message_format import format_message_for_agent, strip_group_sender_prefix
from wechat_mcp.db.reader import HistoryReader
from wechat_mcp.db.shards import md5_table
from wechat_mcp.privacy import PrivacyPolicy

TZ_SH = timezone(timedelta(hours=8))
DEFAULT_SYNC_CFG = paths.DEFAULT_CONFIG_PATH
CACHE_DB = paths.CACHE_DB
DEFAULT_WORK_DIR = paths.DATA_DIR / "tmp_unified"
RCLONE_BIN = paths.RCLONE_BIN

_SHARD_RE = re.compile(r"message_([0-9]+)\.db")
_MSG_TBL_RE = re.compile(r"^Msg_[0-9a-fA-F]{32}$")
_HEX32_BYTES_RE = re.compile(rb"[0-9a-fA-F]{32}")
_MD5_ATTR_RE = re.compile(r'md5="([0-9a-fA-F]{32})"')
_SAFE_NAME_RE = re.compile(r'[\\/:*?"<>|\x00-\x1f]+')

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


def clean_tsv(s: str, limit: int = 1200) -> str:
    txt = re.sub(r"[\t\r\n\x00]+", " ", s or "")
    txt = re.sub(r"\s+", " ", txt).strip()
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
            fixed = re.sub(r"&(?!amp;|lt;|gt;|quot;|apos;|#\d+;|#x[0-9a-fA-F]+;)", "&amp;", snippet)
            return ET.fromstring(fixed)
        except Exception:
            return None


def load_enrichment_maps(cache_db: Path) -> tuple[dict[int, str], dict[str, tuple[str, int, int, str]], dict[str, tuple[str, str]]]:
    voice_map: dict[int, str] = {}
    ocr_map: dict[str, tuple[str, int, int, str]] = {}
    file_map: dict[str, tuple[str, str]] = {}
    if not cache_db.is_file():
        return voice_map, ocr_map, file_map
    conn = sqlite3.connect(f"{cache_db.resolve().as_uri()}?mode=ro", uri=True)
    try:
        for sid, txt in conn.execute("SELECT svr_id, text FROM voice_transcripts WHERE text != ''").fetchall():
            voice_map[int(sid)] = str(txt)
        for key, txt, w, h, rel in conn.execute("SELECT img_key, text, width, height, drive_rel_path FROM image_ocr").fetchall():
            ocr_map[str(key)] = (str(txt or ""), int(w or 0), int(h or 0), str(rel or ""))
        for fn_norm, excerpt, rel in conn.execute("SELECT file_name_norm, text_excerpt, drive_rel_path FROM file_texts").fetchall():
            file_map[str(fn_norm)] = (str(excerpt or ""), str(rel or ""))
    except sqlite3.Error:
        pass
    finally:
        conn.close()
    return voice_map, ocr_map, file_map


def load_official_usernames(contact_db: Path) -> set[str]:
    officials: set[str] = set()
    if not contact_db.is_file():
        return officials
    conn = sqlite3.connect(f"{contact_db.resolve().as_uri()}?mode=ro", uri=True)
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


def is_self_msg(sender_wxid: str, sender_name: str, status: object, self_wxid: str) -> bool:
    if status == 2:
        return True
    swx = (sender_wxid or "").strip().casefold()
    own = (self_wxid or "").strip().casefold()
    own_base = own.rsplit("_", 1)[0] if "_" in own else own
    if swx and (swx == own or (own_base and swx == own_base)):
        return True
    return (sender_name or "").strip().casefold() in {"我", "me", "self"}


def build_table_meta(
    reader: HistoryReader,
    *,
    policy: PrivacyPolicy,
    ignore_officials: bool,
    official_set: set[str],
    include_only_groups: list[str],
) -> tuple[dict[str, dict[str, object]], set[str]]:
    reader.sender._ensure_loaded()
    contact_cache = dict(getattr(reader.sender, "_contact_cache", {}) or {})
    name2id_cache = dict(getattr(reader.sender, "_name2id_cache", {}) or {})
    table_meta: dict[str, dict[str, object]] = {}
    allowed_groups = {g.strip().casefold() for g in include_only_groups if g and g.strip()}

    def _reg(uname: str, disp_override: str = "") -> None:
        if not uname:
            return
        tname = uname if uname.startswith("Msg_") else md5_table(uname)
        if tname in table_meta:
            return
        info = contact_cache.get(uname, {})
        remark = str(info.get("remark") or "")
        nick = str(info.get("nick_name") or "")
        alias = str(info.get("alias") or "")
        disp = disp_override or remark or nick or alias or uname
        is_grp = uname.lower().endswith(("@chatroom", "@im.chatroom"))
        table_meta[tname] = {
            "username": uname,
            "display_name": str(disp),
            "remark": remark,
            "nick_name": nick,
            "alias": alias,
            "is_group": is_grp,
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

    skipped: set[str] = set()
    for tname, meta in table_meta.items():
        uname = str(meta["username"])
        is_grp = bool(meta["is_group"])
        if ignore_officials and is_official_or_system(uname, is_group=is_grp, official_set=official_set):
            skipped.add(tname)
            continue
        if policy.is_excluded(
            uname,
            display_name=str(meta["display_name"]),
            remark=str(meta["remark"]),
            nick_name=str(meta["nick_name"]),
            alias=str(meta["alias"]),
            is_group=is_grp,
        ):
            skipped.add(tname)
            continue
        if is_grp and allowed_groups:
            if (
                str(meta["display_name"]).strip().casefold() not in allowed_groups
                and uname.strip().casefold() not in allowed_groups
            ):
                skipped.add(tname)
    return table_meta, skipped


def safe_session_filename(display_name: str, session_id: str, used_names: dict[str, str]) -> str:
    cleaned = _SAFE_NAME_RE.sub("_", display_name or session_id).strip(". ")
    if not cleaned:
        cleaned = "unnamed"
    if len(cleaned) > 60:
        cleaned = cleaned[:60].rstrip(". ")
    if cleaned.startswith("_"):
        cleaned = "s" + cleaned
    existing_sid = used_names.get(cleaned.casefold())
    if existing_sid is not None and existing_sid != session_id:
        suffix = hashlib.md5(session_id.encode("utf-8")).hexdigest()[:4]
        cleaned = f"{cleaned}_{suffix}"
    used_names[cleaned.casefold()] = session_id
    return cleaned


def unpack_recorditem_inline(rec_xml_str: str) -> str:
    if not rec_xml_str:
        return ""
    unesc = html.unescape(rec_xml_str).strip()
    idx = unesc.find("<")
    if idx < 0:
        return ""
    try:
        rec_root = ET.fromstring(unesc[idx:])
    except Exception:
        return ""
    items = []
    for di in (rec_root.findall(".//datalist/dataitem") or rec_root.findall(".//dataitem"))[:12]:
        sn = (di.findtext("sourcename") or "").strip()
        st = (di.findtext("sourcetime") or "").strip()
        dd = clean_tsv(re.sub(r"<[^>]+>", " ", di.findtext("datadesc") or di.findtext("datatitle") or ""), 140)
        if not dd:
            continue
        prefix = f"[{st} {sn}]" if (st and sn) else (f"[{sn}]" if sn else "")
        items.append(f"{prefix}{dd}")
    total_cnt = len(rec_root.findall(".//datalist/dataitem") or rec_root.findall(".//dataitem"))
    tail = f" …(共{total_cnt}条，完整见03-合并转发聊天记录全展开.md)" if total_cnt > 12 else ""
    return " || ".join(items) + tail if items else ""


def format_inline_enriched(
    *,
    bt: int,
    st: int,
    svr_id: int,
    body: str,
    packed_info: bytes | None,
    sender_wxid: str,
    voice_map: dict[int, str],
    ocr_map: dict[str, tuple[str, int, int, str]],
    file_map: dict[str, tuple[str, str]],
    stats: Counter,
) -> str:
    if bt == 1:
        return clean_tsv(body, 1000) or "[空消息]"

    if bt == 34:
        fmt = format_message_for_agent(body, bt, st, sender_wxid=sender_wxid or None, max_chars=200)
        base = clean_tsv(str(fmt.get("text") or "[语音]"), 100)
        tr = voice_map.get(svr_id, "")
        if tr:
            stats["voice_embedded"] += 1
            return f"{base} 「转写：{clean_tsv(tr, 600)}」"
        return base

    if bt == 3:
        fmt = format_message_for_agent(body, bt, st, sender_wxid=sender_wxid or None, max_chars=200)
        base = clean_tsv(str(fmt.get("text") or "[图片]"), 100)
        candidates: list[str] = []
        if packed_info:
            for m in _HEX32_BYTES_RE.finditer(packed_info):
                candidates.append(m.group(0).decode("ascii").lower())
        m_xml = _MD5_ATTR_RE.search(body)
        if m_xml:
            candidates.append(m_xml.group(1).lower())
        for k in candidates:
            if k in ocr_map:
                ocr_txt, w, h, rel = ocr_map[k]
                dim_s = f"[图片 {w}x{h}]" if (w > 0 and h > 0) else base
                rel_s = f"（原图：{rel}）" if rel else ""
                if ocr_txt:
                    stats["ocr_embedded"] += 1
                    return f"{dim_s} 「图内文字：{clean_tsv(ocr_txt, 350)}」{rel_s}"
                stats["img_linked"] += 1
                return f"{dim_s}{rel_s}"
        return base

    if bt == 49:
        if st == 2000:
            root = parse_xml_safe(body)
            if root is not None:
                ps = (root.findtext(".//wcpayinfo/paysubtype") or "").strip()
                feedesc = clean_tsv(root.findtext(".//wcpayinfo/feedesc") or "", 40)
                memo = clean_tsv(root.findtext(".//wcpayinfo/pay_memo") or "", 150)
                st_lbl = _PAY_SUBTYPE_LABELS.get(ps, f"状态{ps or '?'}")
                parts = [p for p in [feedesc, st_lbl, f"备注:{memo}" if memo else ""] if p]
                stats["transfer_embedded"] += 1
                return f"[转账] {' · '.join(parts)}" if parts else "[转账]"
        elif st == 2001:
            root = parse_xml_safe(body)
            if root is not None:
                title = clean_tsv(
                    root.findtext(".//wcpayinfo/sendertitle")
                    or root.findtext(".//wcpayinfo/receivertitle")
                    or root.findtext(".//appmsg/title")
                    or "",
                    120,
                )
                return f"[红包] {title}" if title else "[红包]"
        elif st == 19:
            root = parse_xml_safe(body)
            if root is not None:
                title = clean_tsv(root.findtext(".//appmsg/title") or "聊天记录", 150)
                rec_raw = (root.findtext(".//appmsg/recorditem") or root.findtext(".//recorditem") or "").strip()
                unpacked = unpack_recorditem_inline(rec_raw)
                if unpacked:
                    stats["forward_embedded"] += 1
                    return f"[合并转发] {title} 「内容：{unpacked}」"
        elif st == 6:
            root = parse_xml_safe(body)
            fname = clean_tsv((root.findtext(".//appmsg/title") or root.findtext(".//appattach/title") or "") if root is not None else "", 200)
            fmt = format_message_for_agent(body, bt, st, sender_wxid=sender_wxid or None, max_chars=300)
            base = clean_tsv(str(fmt.get("text") or "[文件]"), 300)
            if fname and fname.casefold() in file_map:
                excerpt, rel = file_map[fname.casefold()]
                rel_s = f"（原件：{rel}）" if rel else ""
                if excerpt:
                    stats["file_embedded"] += 1
                    return f"{base} 「正文摘录：{clean_tsv(excerpt, 350)}」{rel_s}"
                return f"{base}{rel_s}"
            return base

    fmt = format_message_for_agent(body, bt, st, sender_wxid=sender_wxid or None, max_chars=600)
    txt = clean_tsv(str(fmt.get("text") or ""), 700)
    return txt or f"[类型{bt}消息]"


def flush_buffers(directory: Path, buffers: dict[str, list[str]]) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    for key, lines in buffers.items():
        if not lines:
            continue
        p = directory / f"{key}.tsv"
        with p.open("a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
        lines.clear()


def render_monthly_archives(raw_month_dir: Path, archive_dir: Path, *, incremental: bool = False) -> dict[str, object]:
    archive_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(archive_dir, 0o700)
    monthly_meta = []
    yearly_sessions: dict[str, Counter] = defaultdict(Counter)
    total_msgs = 0

    for tsv in sorted(raw_month_dir.glob("*.tsv")):
        ym = tsv.stem
        yr = ym[:4]
        rows = []
        seen = set()
        sess_cnt: Counter = Counter()
        with tsv.open("r", encoding="utf-8") as fh:
            for line in fh:
                parts = line.rstrip("\n").split("\t", 5)
                if len(parts) != 6:
                    continue
                ts, lid = int(parts[0]), int(parts[1])
                kind, disp, sender, text = parts[2], parts[3], parts[4], parts[5]
                dk = (ts, lid, disp, sender)
                if dk in seen:
                    continue
                seen.add(dk)
                rows.append((ts, lid, kind, disp, sender, text))
                sl = f"[{kind}] {disp}"
                sess_cnt[sl] += 1
                yearly_sessions[yr][sl] += 1
        rows.sort(key=lambda r: (r[0], r[1]))
        total_msgs += len(rows)

        ydir = archive_dir / yr
        ydir.mkdir(parents=True, exist_ok=True)
        os.chmod(ydir, 0o700)
        out_p = ydir / f"{ym}.md"
        lines = [
            f"# 微信历史归档 {ym}（全要素原位上下文版）",
            "",
            f"- **范围**：`{ym}`（时区 `Asia/Shanghai`，含原位语音转写/图片OCR/文件正文/转账/合并转发）",
            f"- **消息总数**：`{len(rows):,}` 条 | **活跃会话**：`{len(sess_cnt):,}` 个",
            "",
            "## 本月活跃会话（Top 30）",
            "",
        ]
        for sl, cnt in sess_cnt.most_common(30):
            lines.append(f"- {sl}: {cnt:,} 条")
        lines.extend(["", "## 按时间顺序完整流水", ""])
        for ts, _lid, kind, disp, sender, text in rows:
            dt_s = datetime.fromtimestamp(ts, tz=TZ_SH).strftime("%m-%d %H:%M:%S")
            lines.append(f"- `{dt_s}` [{kind}·{disp}] **{sender}**: {text}")
        lines.append("")
        md = "\n".join(lines)
        out_p.write_text(md, encoding="utf-8")
        os.chmod(out_p, 0o600)
        tsv.unlink()
        monthly_meta.append({"ym": ym, "rel_path": f"{yr}/{ym}.md", "messages": len(rows), "sessions": len(sess_cnt), "bytes": len(md.encode("utf-8"))})

    if incremental:
        return {"months": len(monthly_meta), "messages": total_msgs}

    idx_lines = [
        "# 微信全量历史归档总索引（2019–2026 全要素原位版）",
        "",
        f"- **生成时间**：`{datetime.now(tz=TZ_SH).strftime('%Y-%m-%d %H:%M:%S %z')}`",
        f"- **覆盖范围**：`{monthly_meta[0]['ym']} ~ {monthly_meta[-1]['ym']}`（`{len(monthly_meta)}` 个月，共 `{total_msgs:,}` 条记录）" if monthly_meta else "- 暂无记录",
        "- **说明**：每条语音转写、图片图内文字、本地文件正文摘录、转账金额及合并转发均已原位嵌入对应消息；按对象连续查上下文请进同级 `chats/` 目录。",
        "",
        "## 一、按月归档文件清单",
        "",
        "| 月份 | 文件路径 | 消息数 | 活跃会话 | 体积 |",
        "|---|---|---:|---:|---:|",
    ]
    for m in reversed(monthly_meta):
        idx_lines.append(f"| {m['ym']} | `{m['rel_path']}` | {m['messages']:,} | {m['sessions']:,} | {human_size(m['bytes'])} |")
    idx_lines.extend(["", "## 二、各年度 Top 20 高频会话", ""])
    for yr in sorted(yearly_sessions.keys(), reverse=True):
        idx_lines.append(f"### {yr} 年")
        for sl, cnt in yearly_sessions[yr].most_common(20):
            idx_lines.append(f"- {sl}: {cnt:,} 条")
        idx_lines.append("")
    idx_p = archive_dir / "00-历史归档总索引.md"
    idx_p.write_text("\n".join(idx_lines), encoding="utf-8")
    os.chmod(idx_p, 0o600)
    return {"months": len(monthly_meta), "messages": total_msgs}


def render_chat_views(
    raw_chat_dir: Path,
    chats_dir: Path,
    sess_key_meta: dict[str, tuple[str, str]],
    *,
    incremental: bool = False,
    target_years: set[str] | None = None,
) -> dict[str, int]:
    """Build chats/<session>.md (splitting >8MB chats by year) and chats/_小会话合集.md."""
    chats_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(chats_dir, 0o700)
    index_rows = []
    small_sections: list[tuple[int, str, str, list[str]]] = []
    files_written = 0

    for tsv in sorted(raw_chat_dir.glob("*.tsv")):
        key = tsv.stem
        kind, disp = sess_key_meta.get(key, ("会话", key))
        rows = []
        seen = set()
        with tsv.open("r", encoding="utf-8") as fh:
            for line in fh:
                parts = line.rstrip("\n").split("\t", 3)
                if len(parts) != 4:
                    continue
                ts, lid = int(parts[0]), int(parts[1])
                sender, text = parts[2], parts[3]
                dk = (ts, lid, sender)
                if dk in seen:
                    continue
                seen.add(dk)
                rows.append((ts, lid, sender, text))
        tsv.unlink()
        if not rows:
            continue
        rows.sort(key=lambda r: (r[0], r[1]))
        first_d = datetime.fromtimestamp(rows[0][0], tz=TZ_SH).strftime("%Y-%m-%d")
        last_d = datetime.fromtimestamp(rows[-1][0], tz=TZ_SH).strftime("%Y-%m-%d")

        if len(rows) < 20:
            block = [f"## [{kind}] {disp}（{len(rows)} 条 | {first_d} ~ {last_d}）", ""]
            for ts, _lid, sender, text in rows:
                dt_s = datetime.fromtimestamp(ts, tz=TZ_SH).strftime("%Y-%m-%d %H:%M:%S")
                block.append(f"- `{dt_s}` **{sender}**: {text}")
            block.append("")
            small_sections.append((rows[-1][0], disp, kind, block))
            index_rows.append((len(rows), kind, disp, first_d, last_d, "_小会话合集.md"))
            continue

        # Estimate size; split by year if > 7 MB
        est_bytes = sum(len(r[3].encode("utf-8")) + 40 for r in rows)
        if est_bytes <= 7 * 1024 * 1024:
            lines = [
                f"# [{kind}] {disp} — 全量上下文记录",
                "",
                f"- **消息总数**：`{len(rows):,}` 条 | **时间跨度**：`{first_d}` ～ `{last_d}`（时区 `Asia/Shanghai`）",
                "",
            ]
            for ts, _lid, sender, text in rows:
                dt_s = datetime.fromtimestamp(ts, tz=TZ_SH).strftime("%Y-%m-%d %H:%M:%S")
                lines.append(f"- `{dt_s}` **{sender}**: {text}")
            lines.append("")
            out_p = chats_dir / f"{key}.md"
            out_p.write_text("\n".join(lines), encoding="utf-8")
            os.chmod(out_p, 0o600)
            files_written += 1
            index_rows.append((len(rows), kind, disp, first_d, last_d, f"{key}.md"))
        else:
            by_yr: dict[str, list[tuple[int, int, str, str]]] = defaultdict(list)
            for r in rows:
                by_yr[datetime.fromtimestamp(r[0], tz=TZ_SH).strftime("%Y")].append(r)
            sdir = chats_dir / key
            sdir.mkdir(parents=True, exist_ok=True)
            os.chmod(sdir, 0o700)
            for yr, yrows in sorted(by_yr.items()):
                if incremental and target_years and yr not in target_years:
                    continue
                ylines = [
                    f"# [{kind}] {disp} — {yr} 年记录",
                    "",
                    f"- **本年消息**：`{len(yrows):,}` 条（全量 `{len(rows):,}` 条，按年拆卷）",
                    "",
                ]
                for ts, _lid, sender, text in yrows:
                    dt_s = datetime.fromtimestamp(ts, tz=TZ_SH).strftime("%m-%d %H:%M:%S")
                    ylines.append(f"- `{dt_s}` **{sender}**: {text}")
                ylines.append("")
                yp = sdir / f"{yr}.md"
                yp.write_text("\n".join(ylines), encoding="utf-8")
                os.chmod(yp, 0o600)
                files_written += 1
            index_rows.append((len(rows), kind, disp, first_d, last_d, f"{key}/（按年分卷）"))

    if incremental:
        return {"sessions": files_written, "files": files_written}

    # Write _小会话合集.md
    if small_sections:
        small_sections.sort(key=lambda x: x[0], reverse=True)
        slines = [
            "# 小会话合集（历史消息 < 20 条的联系人/群）",
            "",
            f"- **收录会话数**：`{len(small_sections):,}` 个",
            "",
        ]
        for _last_ts, _d, _k, blk in small_sections:
            slines.extend(blk)
        sp = chats_dir / "_小会话合集.md"
        sp.write_text("\n".join(slines), encoding="utf-8")
        os.chmod(sp, 0o600)
        files_written += 1

    # Write 00-会话目录索引.md
    index_rows.sort(key=lambda x: x[0], reverse=True)
    idx = [
        "# 微信按会话/群聚合目录索引（`chats/`）",
        "",
        f"- **生成时间**：`{datetime.now(tz=TZ_SH).strftime('%Y-%m-%d %H:%M:%S %z')}`",
        f"- **独立与聚合会话总数**：`{len(index_rows):,}` 个 | **生成文件数**：`{files_written}` 个",
        "",
        "| 类型 | 会话名称 | 消息数 | 起始日期 | 最近日期 | 对应文件 |",
        "|---|---|---:|---|---|---|",
    ]
    for cnt, kind, disp, fd, ld, rel in index_rows:
        safe_disp = disp.replace("|", "\\|")
        idx.append(f"| {kind} | {safe_disp} | {cnt:,} | {fd} | {ld} | `{rel}` |")
    idx.append("")
    ip = chats_dir / "00-会话目录索引.md"
    ip.write_text("\n".join(idx), encoding="utf-8")
    os.chmod(ip, 0o600)
    return {"sessions": len(index_rows), "files": files_written + 1}


def main() -> int:
    ap = argparse.ArgumentParser(description="Build unified inline archive/ and chats/ views.")
    ap.add_argument("--config", type=Path, default=DEFAULT_SYNC_CFG)
    ap.add_argument("--work-dir", type=Path, default=DEFAULT_WORK_DIR)
    ap.add_argument("--incremental-days", type=int, default=0, help="Only refresh current month archive & sessions active in last N days")
    ap.add_argument("--upload", action="store_true")
    args = ap.parse_args()

    now_dt = datetime.now(tz=TZ_SH)
    inc_days = max(0, int(args.incremental_days or 0))
    target_months: set[str] = set()
    target_years: set[str] = set()
    cutoff_ts = 0
    earliest_month_ts = 0
    if inc_days > 0:
        target_months.add(now_dt.strftime("%Y-%m"))
        target_years.add(now_dt.strftime("%Y"))
        if now_dt.day <= 3:
            prev_dt = now_dt.replace(day=1) - timedelta(days=1)
            target_months.add(prev_dt.strftime("%Y-%m"))
            target_years.add(prev_dt.strftime("%Y"))
        first_ym = min(target_months)
        first_dt = datetime.strptime(f"{first_ym}-01 00:00:00", "%Y-%m-%d %H:%M:%S").replace(tzinfo=TZ_SH)
        earliest_month_ts = int(first_dt.timestamp())
        cutoff_ts = int((now_dt - timedelta(days=inc_days)).timestamp())

    sync_cfg = json.loads(args.config.read_text(encoding="utf-8"))
    mcp_cfg = load_config()
    work_dir = args.work_dir.expanduser()
    if work_dir.exists():
        shutil.rmtree(work_dir)
    raw_month = work_dir / "raw_month"
    raw_chat = work_dir / "raw_chat"
    archive_dir = work_dir / "archive"
    chats_dir = work_dir / "chats"
    raw_month.mkdir(parents=True, exist_ok=True)
    raw_chat.mkdir(parents=True, exist_ok=True)
    os.chmod(work_dir, 0o700)

    voice_map, ocr_map, file_map = load_enrichment_maps(CACHE_DB)
    base_policy = PrivacyPolicy.from_env_and_config(mcp_cfg)
    merged_policy = PrivacyPolicy(
        excluded_contacts=tuple(base_policy.excluded_contacts) + tuple(sync_cfg.get("excluded_contacts") or ()),
        excluded_groups=tuple(base_policy.excluded_groups) + tuple(sync_cfg.get("excluded_groups") or ()),
        excluded_tags=base_policy.excluded_tags,
    )
    ignore_officials = bool(sync_cfg.get("ignore_official_accounts", True))
    official_set = load_official_usernames(mcp_cfg.decrypted_dir / "contact/contact.db") if ignore_officials else set()
    include_only_groups = list(sync_cfg.get("include_only_groups") or [])

    reader = HistoryReader(mcp_cfg.decrypted_dir)
    embed_stats: Counter = Counter()
    used_chat_names: dict[str, str] = {}
    sess_key_meta: dict[str, tuple[str, str]] = {}

    try:
        table_meta, skipped = build_table_meta(
            reader,
            policy=merged_policy,
            ignore_officials=ignore_officials,
            official_set=official_set,
            include_only_groups=include_only_groups,
        )
        msg_dir = mcp_cfg.decrypted_dir / "message"
        shard_files = sorted(
            [(int(m.group(1)), p) for p in msg_dir.glob("message_*.db") if (m := _SHARD_RE.fullmatch(p.name)) and not p.is_symlink()],
            key=lambda x: x[0],
        )

        # Activity belongs to a session, even when its history spans several shards.
        active_tables: set[str] = set()
        if inc_days > 0:
            for _, dbp in shard_files:
                conn = sqlite3.connect(f"{dbp.resolve().as_uri()}?mode=ro", uri=True)
                try:
                    for (table,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Msg_%'"):
                        if table in skipped or table in active_tables or not _MSG_TBL_RE.fullmatch(table):
                            continue
                        if conn.execute(f'SELECT 1 FROM "{table}" WHERE create_time >= ? LIMIT 1', (cutoff_ts,)).fetchone():
                            active_tables.add(table)
                finally:
                    conn.close()

        m_buf: dict[str, list[str]] = defaultdict(list)
        c_buf: dict[str, list[str]] = defaultdict(list)
        buf_n = 0

        for _, dbp in shard_files:
            shard_tag = dbp.name
            conn = sqlite3.connect(f"{dbp.resolve().as_uri()}?mode=ro", uri=True)
            try:
                tables = [
                    r[0]
                    for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Msg_%';").fetchall()
                    if _MSG_TBL_RE.fullmatch(r[0])
                ]
                for tname in tables:
                    if tname in skipped:
                        continue
                    meta = table_meta.get(tname) or {"username": tname, "display_name": tname, "is_group": False}
                    uname = str(meta["username"])
                    is_grp = bool(meta["is_group"])
                    kind = "群" if is_grp else "私"
                    disp = clean_tsv(str(meta["display_name"] or uname), 100)
                    chat_key = safe_session_filename(disp, uname, used_chat_names)
                    sess_key_meta[chat_key] = (kind, disp)

                    cols = {r[1] for r in conn.execute(f'PRAGMA table_info("{tname}");').fetchall()}
                    max_ts = 0
                    need_chat = True
                    need_month = True
                    if inc_days > 0:
                        max_row = conn.execute(f'SELECT MAX(create_time) FROM "{tname}";').fetchone()
                        max_ts = int(max_row[0] or 0) if max_row else 0
                        if tname not in active_tables and max_ts < earliest_month_ts:
                            continue
                        need_chat = tname in active_tables
                        need_month = max_ts >= earliest_month_ts

                    ct_col = "WCDB_CT_message_content" if "WCDB_CT_message_content" in cols else "NULL"
                    pi_col = "packed_info_data" if "packed_info_data" in cols else "NULL"
                    where_ts = "946684800" if need_chat else str(earliest_month_ts - 1)
                    sql = (
                        f'SELECT local_id, server_id, local_type, real_sender_id, create_time, status, '
                        f'message_content, compress_content, {ct_col}, {pi_col} '
                        f'FROM "{tname}" WHERE create_time > {where_ts};'
                    )
                    cur = conn.execute(sql)
                    while True:
                        batch = cur.fetchmany(2000)
                        if not batch:
                            break
                        for lid, svr_id, raw_type, rsid, ts_raw, status, msg_c, comp_c, wc_ct, pi_data in batch:
                            ts = int(ts_raw or 0)
                            ym = datetime.fromtimestamp(ts, tz=TZ_SH).strftime("%Y-%m")
                            emit_month = (inc_days == 0) or (need_month and ym in target_months)
                            emit_chat = need_chat
                            if not emit_month and not emit_chat:
                                continue
                            rt = int(raw_type or 0)
                            bt = rt & 0xFFFFFFFF if rt > 0xFFFFFFFF else rt
                            st = (rt >> 32) & 0xFFFFFFFF if rt > 0xFFFFFFFF else 0

                            swx, sname = reader.sender.resolve(shard_tag, int(rsid or 0))
                            if is_self_msg(swx, sname, status, mcp_cfg.wxid):
                                sender_lbl = "我"
                            elif not is_grp:
                                sender_lbl = disp
                            else:
                                sender_lbl = clean_tsv(sname or swx or "群成员", 80)

                            raw_dec = decompress_content(msg_c, wc_ct, comp_c)
                            body = strip_group_sender_prefix(raw_dec, sender_wxid=swx or None)
                            text = format_inline_enriched(
                                bt=bt,
                                st=st,
                                svr_id=int(svr_id or 0),
                                body=body,
                                packed_info=bytes(pi_data) if pi_data else None,
                                sender_wxid=swx,
                                voice_map=voice_map,
                                ocr_map=ocr_map,
                                file_map=file_map,
                                stats=embed_stats,
                            )
                            if emit_month:
                                m_buf[ym].append(f"{ts}\t{int(lid or 0)}\t{kind}\t{disp}\t{sender_lbl}\t{text}")
                            if emit_chat:
                                c_buf[chat_key].append(f"{ts}\t{int(lid or 0)}\t{sender_lbl}\t{text}")
                            buf_n += 1
                            if buf_n >= 20000:
                                flush_buffers(raw_month, m_buf)
                                flush_buffers(raw_chat, c_buf)
                                buf_n = 0
            finally:
                conn.close()
        flush_buffers(raw_month, m_buf)
        flush_buffers(raw_chat, c_buf)
    finally:
        reader.shards.close()

    arch_stats = render_monthly_archives(raw_month, archive_dir, incremental=(inc_days > 0))
    chat_stats = render_chat_views(
        raw_chat,
        chats_dir,
        sess_key_meta,
        incremental=(inc_days > 0),
        target_years=target_years if inc_days > 0 else None,
    )
    shutil.rmtree(raw_month, ignore_errors=True)
    shutil.rmtree(raw_chat, ignore_errors=True)

    if args.upload:
        raw_remote = str(sync_cfg["rclone_remote"])
        for sub in ("archive", "chats"):
            sub_dir = work_dir / sub
            if sub_dir.is_dir() and any(sub_dir.rglob("*.md")):
                target = paths.resolve_rclone_target(raw_remote, sub, ensure_local_dir=True)
                subprocess.run(
                    [RCLONE_BIN, "copy", "--checksum", str(sub_dir), target, "--transfers", "4", "--checkers", "6"],
                    check=True,
                    capture_output=True,
                    text=True,
                )
                subprocess.run(
                    [RCLONE_BIN, "check", str(sub_dir), target, "--one-way", "--checkers", "4", "--fast-list"],
                    check=True, capture_output=True, text=True,
                )
        shutil.rmtree(work_dir, ignore_errors=True)

    print(
        json.dumps(
            {
                "archive": arch_stats,
                "chats": chat_stats,
                "embedded": dict(embed_stats),
                "uploaded": bool(args.upload),
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
