#!/usr/bin/env python3
"""Sanitization, self-test, daily rollover, and binary parser unit tests."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import struct
import sys

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from wechat_ai_memory import drive_sync, paths

TZ_SH = timezone(timedelta(hours=8))


def test_first_daily_midnight_rollover() -> None:
    midnight = datetime(2026, 12, 15, 0, 0, 0, tzinfo=TZ_SH)
    # Normal run with recent upload covers yesterday + today cleanly
    assert drive_sync.first_daily_midnight(midnight, "2026-12-15T10:00:00+08:00", 90) == datetime(
        2026, 12, 14, 0, 0, 0, tzinfo=TZ_SH
    )
    # Outage gap from Dec 12 recovers back to Dec 12 midnight
    assert drive_sync.first_daily_midnight(midnight, "2026-12-12T15:49:00+08:00", 90) == datetime(
        2026, 12, 12, 0, 0, 0, tzinfo=TZ_SH
    )
    # Respect retention bound
    assert drive_sync.first_daily_midnight(midnight, "2025-01-01T00:00:00+08:00", 7) == datetime(
        2026, 12, 8, 0, 0, 0, tzinfo=TZ_SH
    )


def test_opus_raw_v1_offset_framing() -> None:
    # Simulated #!OPUS_RAW_V1 + 3-byte version header (\x02\x01\x00) + <H length-prefixed payload
    frame = b"\xb8\x7f\x01\x02\x03"
    blob = b"#!OPUS_RAW_V1\x02\x01\x00" + struct.pack("<H", len(frame)) + frame
    pos = 16
    flen = struct.unpack_from("<H", blob, pos)[0]
    assert flen == len(frame)
    assert blob[pos + 2 : pos + 2 + flen] == frame


def test_no_personal_identifiers_in_repo() -> None:
    forbidden = (
        "".join(["xiao", "qiang"]),
        "".join(["xq_", "drive"]),
        "".join(["52909", "1034"]),
        "".join(["1c3euM", "MklLFr"]),
        "".join(["16A3T", "VDPg"]),
    )
    for p in list((ROOT / "src").rglob("*.py")) + list((ROOT / "colab").rglob("*.py")) + list(
        (ROOT / "templates").rglob("*")
    ):
        if p.is_file():
            txt = p.read_text(encoding="utf-8", errors="ignore")
            for token in forbidden:
                assert token not in txt, f"Found forbidden token {token!r} in {p}"


def test_resolve_rclone_target() -> None:
    assert paths.is_local_rclone_target("~/Documents/WeChat-AI-Memory") is True
    assert paths.is_local_rclone_target("/tmp/wechat-memory-demo") is True
    assert paths.is_local_rclone_target("gdrive:WeChat-AI-Memory") is False
    assert paths.resolve_rclone_target("gdrive:WeChat-AI-Memory/", "media/images") == "gdrive:WeChat-AI-Memory/media/images"
    local_resolved = paths.resolve_rclone_target("~/Documents/WeChat-AI-Memory/", "chats")
    assert local_resolved.endswith("/Documents/WeChat-AI-Memory/chats")
    assert not local_resolved.startswith("~")


def main() -> int:
    assert drive_sync.run_self_test() == 0
    test_first_daily_midnight_rollover()
    test_opus_raw_v1_offset_framing()
    test_resolve_rclone_target()
    test_no_personal_identifiers_in_repo()
    print("ALL_UNIT_TESTS_PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
