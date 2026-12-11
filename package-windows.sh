#!/usr/bin/env bash
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
WS_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
OUT_DIR="${1:-$WS_ROOT/dist}"
mkdir -p "$OUT_DIR"
OUT_DIR="$(cd "$OUT_DIR" && pwd)"
PKG_NAME="utopia-lite-windows11-$(date +%Y%m%d-%H%M%S)"
BUILD="$(mktemp -d "$OUT_DIR/.windows-build.XXXXXX")"
trap 'rm -rf "$BUILD"' EXIT
PKG="$BUILD/$PKG_NAME"
mkdir -p "$PKG/utopia-lite"

for item in app assets content ui; do
    cp -r "$SCRIPT_DIR/$item" "$PKG/utopia-lite/$item"
done
for item in dash_app.py mcp_server.py README.md README-WINDOWS.md requirements.txt schema.sql seed.py LICENSE setup-windows.cmd run-windows.cmd windows.ps1 windows_data.py; do
    cp "$SCRIPT_DIR/$item" "$PKG/utopia-lite/$item"
done
cp "$SCRIPT_DIR/README-WINDOWS.md" "$PKG/README-WINDOWS.md"
find "$PKG" -type d -name '__pycache__' -prune -exec rm -rf {} +
find "$PKG" -type f -name '*.pyc' -delete
SUSPECT_FILE="$(find "$PKG" -type f \( -name '.env' -o -name '.env.*' -o -name '.netrc' -o -name 'pip.conf' -o -name '*.key' -o -name '*credentials*.json' -o -name '*.db' -o -name '*.sqlite*' \) -print -quit)"
if [[ -n "$SUSPECT_FILE" ]]; then
    printf 'Packaging aborted: unexpected private file %s\n' "$SUSPECT_FILE" >&2
    exit 1
fi

printf 'Backing up local databases...\n'
PY="${PY:-$SCRIPT_DIR/.venv/bin/python}"
DATA_ROOT="${UTOPIA_DATA_ROOT:-${XDG_DATA_HOME:-$HOME/.local/share}/utopia-lite}"
"$PY" "$SCRIPT_DIR/windows_data.py" snapshot \
    "${UTOPIA_LITE_DB:-$SCRIPT_DIR/utopia-lite.db}" \
    "$PKG/utopia-lite/data" \
    "${UTOPIA_MARKDOWN_ROOT:-$DATA_ROOT/markdown}"

printf 'Copying bundled models...\n'
mkdir -p "$PKG/models"
cp -r "$WS_ROOT/models/blobs" "$WS_ROOT/models/manifests" "$PKG/models/"
(
    cd "$PKG"
    find . -type f -print0 | sort -z | xargs -0 sha256sum > MANIFEST.sha256
)
printf 'Creating %s.zip...\n' "$PKG_NAME"
(
    cd "$BUILD"
    zip -q -r -6 "$OUT_DIR/$PKG_NAME.zip" "$PKG_NAME" -x "$PKG_NAME/models/*"
    zip -q -r -0 "$OUT_DIR/$PKG_NAME.zip" "$PKG_NAME/models"
)
(
    cd "$OUT_DIR"
    sha256sum "$PKG_NAME.zip" > "$PKG_NAME.zip.sha256"
)
printf 'Created: %s/%s.zip\n' "$OUT_DIR" "$PKG_NAME"
ls -lh "$OUT_DIR/$PKG_NAME.zip"