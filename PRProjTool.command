#!/bin/zsh
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR"

PY=""
CANDIDATES=(
  "/Library/Frameworks/Python.framework/Versions/Current/bin/python3"
  "/opt/homebrew/bin/python3"
  "/usr/local/bin/python3"
  "$HOME/.workbuddy/binaries/python/versions/current/bin/python3"
  "$HOME/.workbuddy/binaries/python/versions/3.13.12/bin/python3"
)

for p in "$HOME"/.workbuddy/binaries/python/versions/*/bin/python3(N); do
  [ -x "$p" ] && CANDIDATES+=("$p")
done

PATH_PY="$(command -v python3 2>/dev/null || true)"
[ -n "$PATH_PY" ] && CANDIDATES+=("$PATH_PY")

for p in "${CANDIDATES[@]}"; do
  [ -n "$p" ] || continue
  [ -x "$p" ] || continue
  if "$p" -c "import tkinter; assert tkinter.TkVersion >= 8.6" >/dev/null 2>&1; then
    PY="$p"
    break
  fi
done

if [ -z "$PY" ]; then
  osascript -e 'display dialog "未找到带可用图形界面支持(Tk >= 8.6)的 Python。\n\nmacOS 系统自带的 Python 3.9 (Tk 8.5) 会导致闪退。\n请从 python.org 安装新版 Python 3，或运行 brew install python-tk。" buttons {"确定"} with icon stop' >/dev/null 2>&1 || true
  echo "错误：未找到带 Tk >= 8.6 的 Python，退出。" >&2
  exit 1
fi

exec "$PY" main.py
