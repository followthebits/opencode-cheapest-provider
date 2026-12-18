#!/usr/bin/env bash
# Remove the cheapest-provider tooling installed by install.sh.
# Leaves opencode.jsonc and its model entries untouched.
set -euo pipefail

CONFIG="${OPENCODE_CONFIG:-$HOME/.config/opencode/opencode.jsonc}"
BIN_DIR="$(dirname "$CONFIG")/bin"
WRAPPER="${OPENCODE_CHEAPEST_WRAPPER:-$HOME/.local/bin/opencode}"
SHIM="${OPENCODE_CHEAPEST_SHIM:-$HOME/.local/bin/cheapest-provider}"

say() { printf '%s\n' "$*"; }

if [ -f "$WRAPPER" ] && grep -q "cheapest-provider wrapper" "$WRAPPER" 2>/dev/null; then
    rm -f "$WRAPPER"
    say "removed wrapper: $WRAPPER"
elif [ -f "$WRAPPER" ]; then
    say "left $WRAPPER alone (not our wrapper)"
fi

if [ -f "$SHIM" ] && grep -q "cheapest-provider shim" "$SHIM" 2>/dev/null; then
    rm -f "$SHIM"
    say "removed command: $SHIM"
fi

for file in "$BIN_DIR/cheapest-provider.py" "$BIN_DIR/verify-cheapest-provider.sh"; do
    if [ -f "$file" ]; then
        rm -f "$file"
        say "removed: $file"
    fi
done
rm -rf "$BIN_DIR/__pycache__"

PY=""
for candidate in python3 python3.13 python3.12 python3.11 python3.10; do
    if command -v "$candidate" >/dev/null 2>&1; then
        PY="$candidate"
        break
    fi
done

for rc in "$HOME/.bashrc" "$HOME/.zshrc" "$HOME/.bash_profile" "$HOME/.profile"; do
    [ -f "$rc" ] || continue
    if grep -qF "# >>> cheapest-provider wrapper >>>" "$rc" 2>/dev/null; then
        if [ -n "$PY" ]; then
            "$PY" - "$rc" <<'PY'
import re
import sys
from pathlib import Path

path = Path(sys.argv[1])
text = path.read_text(encoding="utf-8")
text = re.sub(
    r"\n?# >>> cheapest-provider wrapper >>>.*?# <<< cheapest-provider wrapper <<<\n?",
    "\n",
    text,
    flags=re.S,
)
path.write_text(text, encoding="utf-8")
PY
            say "removed PATH block from $rc"
        else
            say "warning: python3 not found; remove the PATH block from $rc manually"
        fi
    fi
done

say ""
say "Model entries in $CONFIG were left untouched."
say "Remove them individually with: cheapest-provider --remove <url-or-slug>"
