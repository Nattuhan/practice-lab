#!/bin/bash
set -euo pipefail

repo_root="$(cd "$(dirname "$0")/.." && pwd)"
source_png="$repo_root/desktop/assets/practicelab-icon.png"
output="$repo_root/desktop/assets/practicelab-icon.icns"
temporary_root="$(mktemp -d "${TMPDIR:-/tmp}/practicelab-icon.XXXXXX")"
iconset="$temporary_root/PracticeLab.iconset"
trap 'rm -rf "$temporary_root"' EXIT

build_icns() {
  local source_png="$1"
  local output="$2"
  local iconset="$temporary_root/$(basename "$output" .icns).iconset"
  mkdir -p "$iconset"
  for size in 16 32 128 256 512; do
    sips -z "$size" "$size" "$source_png" --out "$iconset/icon_${size}x${size}.png" >/dev/null
    double=$((size * 2))
    sips -z "$double" "$double" "$source_png" --out "$iconset/icon_${size}x${size}@2x.png" >/dev/null
  done
  iconutil -c icns "$iconset" -o "$output"
}

build_icns "$source_png" "$output"
dev_source_png="$repo_root/desktop/assets/practicelab-icon-dev.png"
dev_output="$repo_root/desktop/assets/practicelab-icon-dev.icns"
if [ -f "$dev_source_png" ]; then
  build_icns "$dev_source_png" "$dev_output"
fi
echo "Prepared macOS application icon."
