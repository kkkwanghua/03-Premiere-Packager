#!/bin/zsh
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
VERSION="$(python3 - <<'PY'
import json
from pathlib import Path
print(json.loads(Path("package.json").read_text(encoding="utf8"))["version"])
PY
)"
APP_NAME="Premiere Project Packager-v${VERSION}"
BUNDLE_ID="com.kkkwanghua.premiereprojectpackager"
NODE_BIN="$(command -v node || true)"
if [[ -z "$NODE_BIN" ]]; then
  echo "Error: node is required to build this app." >&2
  exit 1
fi

cd "$SCRIPT_DIR"

echo "=========================================="
echo "Premiere Project Packager v${VERSION}"
echo "=========================================="

echo "[1/4] Cleaning build output..."
/bin/rm -rf build "${APP_NAME}.spec"
mkdir -p dist
find dist -mindepth 1 -maxdepth 1 -exec /bin/rm -rf {} +

echo "[2/4] Generating icon..."
python3 scripts/generate_icon_assets.py

echo "[3/4] Building macOS app..."
python3 -m PyInstaller \
  --noconfirm \
  --clean \
  --windowed \
  --name "$APP_NAME" \
  --osx-bundle-identifier "$BUNDLE_ID" \
  --icon "$SCRIPT_DIR/assets/PremiereProjectPackager.icns" \
  --hidden-import tkinterdnd2 \
  --add-binary "$NODE_BIN:." \
  --add-data "$SCRIPT_DIR/prproj_tool_core.js:." \
  --add-data "$SCRIPT_DIR/package.json:." \
  --add-data "$SCRIPT_DIR/tkinterdnd2:tkinterdnd2" \
  main.py

APP_PATH="$SCRIPT_DIR/dist/${APP_NAME}.app"
PLIST_PATH="$APP_PATH/Contents/Info.plist"

echo "[4/4] Setting bundle metadata..."
/usr/libexec/PlistBuddy -c "Set :CFBundleShortVersionString ${VERSION}" "$PLIST_PATH"
/usr/libexec/PlistBuddy -c "Set :CFBundleVersion ${VERSION}" "$PLIST_PATH" 2>/dev/null \
  || /usr/libexec/PlistBuddy -c "Add :CFBundleVersion string ${VERSION}" "$PLIST_PATH"
/usr/libexec/PlistBuddy -c "Set :NSRemovableVolumesUsageDescription 需要访问外置磁盘以复制Premiere工程素材" "$PLIST_PATH" 2>/dev/null \
  || /usr/libexec/PlistBuddy -c "Add :NSRemovableVolumesUsageDescription string 需要访问外置磁盘以复制Premiere工程素材" "$PLIST_PATH"
/usr/libexec/PlistBuddy -c "Set :NSNetworkVolumesUsageDescription 需要访问网络磁盘以复制Premiere工程素材" "$PLIST_PATH" 2>/dev/null \
  || /usr/libexec/PlistBuddy -c "Add :NSNetworkVolumesUsageDescription string 需要访问网络磁盘以复制Premiere工程素材" "$PLIST_PATH"

echo "Re-signing bundle after metadata changes..."
codesign --force --deep --sign - "$APP_PATH"

echo ""
echo "Built app: $APP_PATH"
