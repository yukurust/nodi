#!/bin/bash
# Build a standalone, ad-hoc signed Nodi.app (Python/uv not required on the target Mac).
#
# Usage:
#   scripts/build_app.sh                    # build into nodi/dist
#   scripts/build_app.sh --skip-smoke       # skip the offscreen GUI self-test
#   scripts/build_app.sh --copy-to ~/Downloads
#   scripts/build_app.sh --copy-to ~/Downloads --force
#
# Outputs:
#   dist/Nodi.app
#   dist/Nodi-<version>.zip
set -euo pipefail

cd "$(dirname "$0")/.."
ROOT="$PWD"

MODEL_URL="https://storage.googleapis.com/mediapipe-models/face_landmarker/face_landmarker/float16/1/face_landmarker.task"
MODEL_CACHE="${HOME}/.cache/nodi/face_landmarker.task"

COPY_TO=""
FORCE=0
SKIP_SMOKE=0
while [ $# -gt 0 ]; do
  case "$1" in
    --copy-to)
      COPY_TO="${2:?--copy-to needs a directory}"
      shift 2
      ;;
    --force)
      FORCE=1
      shift
      ;;
    --skip-smoke)
      SKIP_SMOKE=1
      shift
      ;;
    -h|--help)
      sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
    *)
      echo "error: unknown option: $1" >&2
      exit 2
      ;;
  esac
done

command -v uv >/dev/null 2>&1 || { echo "error: uv is required to build" >&2; exit 1; }
command -v codesign >/dev/null 2>&1 || { echo "error: codesign is required" >&2; exit 1; }
command -v ditto >/dev/null 2>&1 || { echo "error: ditto is required" >&2; exit 1; }

if command -v rsvg-convert >/dev/null 2>&1 && command -v iconutil >/dev/null 2>&1; then
  ./scripts/make_icon.sh
else
  [ -f assets/AppIcon.icns ] || { echo "error: assets/AppIcon.icns is missing" >&2; exit 1; }
  [ -f assets/menubar-icon.png ] || { echo "error: assets/menubar-icon.png is missing" >&2; exit 1; }
fi

echo "==> Syncing dependencies (including the build group)"
uv sync --group build

BUILD_DIR="$ROOT/build"
DIST_DIR="$ROOT/dist"
PYI_WORK="$BUILD_DIR/pyinstaller"
PYI_SPEC="$BUILD_DIR/spec"
rm -rf "$PYI_WORK" "$PYI_SPEC" "$DIST_DIR"
mkdir -p "$BUILD_DIR/model" "$PYI_SPEC"

echo "==> Preparing face_landmarker.task for offline first launch"
MODEL_DEST="$BUILD_DIR/model/face_landmarker.task"
if [ -s "$MODEL_CACHE" ] && [ "$(wc -c < "$MODEL_CACHE" | tr -d ' ')" -ge 1000000 ]; then
  cp "$MODEL_CACHE" "$MODEL_DEST"
else
  curl -fL --retry 3 "$MODEL_URL" -o "$MODEL_DEST"
fi
MODEL_SIZE="$(wc -c < "$MODEL_DEST" | tr -d ' ')"
if [ "$MODEL_SIZE" -lt 1000000 ]; then
  echo "error: face_landmarker.task is too small ($MODEL_SIZE bytes)" >&2
  exit 1
fi

VERSION="$(uv run --group build python -c 'import nodi; print(nodi.__version__)')"
echo "==> Building Nodi.app (version $VERSION)"

uv run --group build pyinstaller \
  --noconfirm --clean --windowed \
  --name Nodi \
  --distpath "$DIST_DIR" \
  --workpath "$PYI_WORK" \
  --specpath "$PYI_SPEC" \
  --paths "$ROOT/src" \
  --icon "$ROOT/assets/AppIcon.icns" \
  --osx-bundle-identifier com.yukurust.nodi \
  --collect-all mediapipe \
  --hidden-import hid \
  --hidden-import rumps \
  --hidden-import AVFoundation \
  --hidden-import Quartz \
  --hidden-import ApplicationServices \
  "$ROOT/scripts/nodi_launcher.py"

APP="$DIST_DIR/Nodi.app"
[ -d "$APP" ] || { echo "error: $APP was not created" >&2; exit 1; }

echo "==> Bundling icon assets and the offline face model"
mkdir -p "$APP/Contents/Resources/assets"
cp -R assets/. "$APP/Contents/Resources/assets/"
cp assets/AppIcon.icns "$APP/Contents/Resources/AppIcon.icns"
cp "$MODEL_DEST" "$APP/Contents/Resources/face_landmarker.task"

echo "==> Finalizing Info.plist"
uv run --group build python - "$APP/Contents/Info.plist" "$VERSION" <<'PY'
import plistlib
import sys

path, version = sys.argv[1], sys.argv[2]
with open(path, "rb") as handle:
    info = plistlib.load(handle)
info.update(
    {
        "CFBundleName": "Nodi",
        "CFBundleDisplayName": "Nodi",
        "CFBundleIdentifier": "com.yukurust.nodi",
        "CFBundleShortVersionString": version,
        "CFBundleVersion": version,
        "CFBundleIconFile": "AppIcon",
        "CFBundleDevelopmentRegion": "ja",
        "CFBundlePackageType": "APPL",
        "CFBundleInfoDictionaryVersion": "6.0",
        "NSPrincipalClass": "NSApplication",
        "NSCameraUsageDescription": (
            "頭の向きを推定してマウスカーソルを動かすためにカメラを使用します。"
        ),
        "LSApplicationCategoryType": "public.app-category.utilities",
        "NSHighResolutionCapable": True,
        "LSMinimumSystemVersion": "13.0",
        "NSHumanReadableCopyright": "© 2026 yukurust contributors",
        "LSUIElement": False,
    }
)
# A regular app with a Dock icon and application menu (never a background-only agent):
# LSUIElement stays explicitly false in the bundled Info.plist.
info["LSUIElement"] = False
info.pop("LSBackgroundOnly", None)
with open(path, "wb") as handle:
    plistlib.dump(info, handle, sort_keys=False)
PY
plutil -lint "$APP/Contents/Info.plist" >/dev/null

# COLLECT leaves a duplicate raw directory next to the .app; the .app is self-contained.
rm -rf "$DIST_DIR/Nodi"

echo "==> Ad-hoc signing"
codesign --force --deep --sign - "$APP"
codesign --verify --deep --strict --verbose=2 "$APP" 2>&1 | tail -2

if [ "$SKIP_SMOKE" = "0" ]; then
  echo "==> Offscreen GUI/import self-test"
  NODI_SMOKE_TEST=1 "$APP/Contents/MacOS/Nodi"
fi
"$APP/Contents/MacOS/Nodi" --version

ZIP="$DIST_DIR/Nodi-${VERSION}.zip"
echo "==> Creating $ZIP"
ditto -c -k --sequesterRsrc --keepParent "$APP" "$ZIP"
shasum -a 256 "$APP/Contents/MacOS/Nodi" "$ZIP"

if [ -n "$COPY_TO" ]; then
  mkdir -p "$COPY_TO"
  APP_DEST="$COPY_TO/Nodi.app"
  ZIP_DEST="$COPY_TO/Nodi-${VERSION}.zip"
  for target in "$APP_DEST" "$ZIP_DEST"; do
    if [ -e "$target" ] && [ "$FORCE" != 1 ]; then
      echo "error: $target already exists; refusing to overwrite (use --force)" >&2
      exit 1
    fi
  done
  rm -rf "$APP_DEST"
  cp -R "$APP" "$COPY_TO/"
  cp "$ZIP" "$ZIP_DEST"
  echo "==> Copied to $APP_DEST and $ZIP_DEST"
fi

echo "==> Done: $APP"
echo "    ZIP: $ZIP"
