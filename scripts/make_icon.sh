#!/bin/bash
# Regenerate assets/AppIcon.icns, assets/icon-1024.png and assets/menubar-icon.png
# from the SVG sources. Requires rsvg-convert (librsvg) and the macOS iconutil.
set -euo pipefail

cd "$(dirname "$0")/.."
ASSETS="assets"
ICONSET="$(mktemp -d)/AppIcon.iconset"
mkdir -p "$ICONSET"

render() {
  local size="$1" out="$2"
  rsvg-convert -w "$size" -h "$size" "$ASSETS/icon.svg" -o "$out"
}

render 16 "$ICONSET/icon_16x16.png"
render 32 "$ICONSET/icon_16x16@2x.png"
render 32 "$ICONSET/icon_32x32.png"
render 64 "$ICONSET/icon_32x32@2x.png"
render 128 "$ICONSET/icon_128x128.png"
render 256 "$ICONSET/icon_128x128@2x.png"
render 256 "$ICONSET/icon_256x256.png"
render 512 "$ICONSET/icon_256x256@2x.png"
render 512 "$ICONSET/icon_512x512.png"
render 1024 "$ICONSET/icon_512x512@2x.png"

iconutil -c icns "$ICONSET" -o "$ASSETS/AppIcon.icns"
cp "$ICONSET/icon_512x512@2x.png" "$ASSETS/icon-1024.png"
rsvg-convert -w 64 -h 64 "$ASSETS/menubar-icon.svg" -o "$ASSETS/menubar-icon.png"
rm -rf "$(dirname "$ICONSET")"

echo "Wrote $ASSETS/AppIcon.icns, $ASSETS/icon-1024.png, $ASSETS/menubar-icon.png"
