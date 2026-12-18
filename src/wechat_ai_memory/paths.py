"""Centralized, zero-hardcoded runtime paths and tool discovery."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import tempfile

DEFAULT_CONFIG_PATH = Path(
    os.environ.get("WECHAT_AI_MEMORY_CONFIG", "~/.config/wechat-ai-memory/config.json")
).expanduser()

DATA_DIR = Path(
    os.environ.get("WECHAT_AI_MEMORY_DATA_DIR", "~/.local/share/wechat-ai-memory")
).expanduser()

STATE_PATH = DATA_DIR / "state.json"
CACHE_DB = DATA_DIR / "enrichment_cache.sqlite"
OUT_DIR_DEFAULT = DATA_DIR / "out"

MODEL_PATH = Path(
    os.environ.get(
        "WECHAT_WHISPER_MODEL",
        str(DATA_DIR / "models" / "ggml-large-v3-turbo-q5_0.bin"),
    )
).expanduser()

RCLONE_BIN = os.environ.get("RCLONE_BIN") or shutil.which("rclone") or "/opt/homebrew/bin/rclone"
WHISPER_CLI = (
    os.environ.get("WHISPER_CLI") or shutil.which("whisper-cli") or "/opt/homebrew/bin/whisper-cli"
)
PYMUPDF_BIN = os.environ.get("PYMUPDF_BIN") or shutil.which("pymupdf") or "pymupdf"
TEXTUTIL_BIN = os.environ.get("TEXTUTIL_BIN") or shutil.which("textutil") or "/usr/bin/textutil"
TMP_ROOT = Path(tempfile.gettempdir())
