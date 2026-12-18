#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
TMPL_DIR="${REPO_ROOT}/templates"

MODE="dry-run"
if [ "${1:-}" = "--install" ]; then
  MODE="install"
elif [ "${1:-}" != "--dry-run" ] && [ -n "${1:-}" ]; then
  echo "Usage: $0 [--dry-run | --install]" >&2
  exit 2
fi

PYTHON_BIN="${WECHAT_MEMORY_PYTHON:-$(command -v python3)}"
WECHAT_DB_DIR="${WECHAT_DB_DIR:-$HOME/Library/Containers/com.tencent.xinWeChat/Data/Documents/xwechat_files/demo_wxid/db_storage}"
WECHAT_WXID="${WECHAT_WXID:-demo_wxid}"
DATA_DIR="${WECHAT_AI_MEMORY_DATA_DIR:-$HOME/.local/share/wechat-ai-memory}"
BIN_PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
OUT_LA_DIR="${HOME}/Library/LaunchAgents"

if [ "$MODE" = "install" ]; then
  if [ "$WECHAT_WXID" = "demo_wxid" ] || [[ "$WECHAT_DB_DIR" == *"demo_wxid"* ]]; then
    echo "ERROR: Please set WECHAT_DB_DIR and WECHAT_WXID before running --install." >&2
    exit 1
  fi
  mkdir -p "$OUT_LA_DIR" "$DATA_DIR"
  chmod 700 "$DATA_DIR"
fi

TMP_RENDER_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_RENDER_DIR"' EXIT

for name in com.wechat-ai-memory.drive-sync com.wechat-ai-memory.daily-archive; do
  tmpl="${TMPL_DIR}/${name}.plist.tmpl"
  rendered="${TMP_RENDER_DIR}/${name}.plist"
  python3 - "$tmpl" "$rendered" "$PYTHON_BIN" "$HOME" "$WECHAT_DB_DIR" "$WECHAT_WXID" "$BIN_PATH" "$DATA_DIR" <<'PY'
import html
import sys
from pathlib import Path

tmpl_p, out_p, py_bin, home, db_dir, wxid, path_env, data_dir = sys.argv[1:]
txt = Path(tmpl_p).read_text(encoding="utf-8")
for k, v in (
    ("__PYTHON_BIN__", html.escape(py_bin)),
    ("__HOME__", html.escape(home)),
    ("__WECHAT_DB_DIR__", html.escape(db_dir)),
    ("__WECHAT_WXID__", html.escape(wxid)),
    ("__BIN_PATH__", html.escape(path_env)),
    ("__DATA_DIR__", html.escape(data_dir)),
):
    txt = txt.replace(k, v)
Path(out_p).write_text(txt, encoding="utf-8")
PY
  plutil -lint "$rendered"
  if [ "$MODE" = "install" ]; then
    target="${OUT_LA_DIR}/${name}.plist"
    cp "$rendered" "$target"
    chmod 644 "$target"
    launchctl bootout "gui/$(id -u)/${name}" 2>/dev/null || true
    launchctl bootstrap "gui/$(id -u)" "$target"
    echo "INSTALLED ${target}"
  else
    echo "DRY_RUN_VALIDATED ${name}.plist"
  fi
done
