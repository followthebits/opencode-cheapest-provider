#!/usr/bin/env bash
# Remove the cheapest-provider tooling installed by install.sh.
# Leaves opencode.jsonc and its model entries untouched.
set -euo pipefail

CONFIG="${OPENCODE_CONFIG:-$HOME/.config/opencode/opencode.jsonc}"
BIN_DIR="$(dirname "$CONFIG")/bin"
WRAPPER="${OPENCODE_CHEAPEST_WRAPPER:-$HOME/.local/bin/opencode}"

say() { printf '%s\n' "$*"; }

if [ -f "$WRAPPER" ] && grep -q "cheapest-provider wrapper" "$WRAPPER" 2>/dev/null; then
    rm -f "$WRAPPER"
    say "removed wrapper: $WRAPPER"
elif [ -f "$WRAPPER" ]; then
    say "left $WRAPPER alone (not our wrapper)"
fi

for file in "$BIN_DIR/cheapest-provider.py" "$BIN_DIR/verify-cheapest-provider.sh"; do
    if [ -f "$file" ]; then
        rm -f "$file"
        say "removed: $file"
    fi
done
rm -rf "$BIN_DIR/__pycache__"

for rc in "$HOME/.bashrc" "$HOME/.zshrc"; do
    [ -f "$rc" ] || continue
    if grep -qF "# >>> cheapest-provider wrapper >>>" "$rc" 2>/dev/null; then
        python3 - "$rc" <<'PY'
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
    fi
done

say ""
say "Model entries in $CONFIG were left untouched."
say "Remove them individually with: cheapest-provider.py --remove <url-or-slug>"
