#!/usr/bin/env bash
# Install the cheapest-provider check and the opencode wrapper from this repo.
#
#   ./install.sh                                  # tooling only, no models added
#   ./install.sh https://openrouter.ai/<author>/<model> [...]
#
# Optional overrides:
#   OPENCODE_CONFIG=/path/to/opencode.jsonc
#   OPENCODE_CHEAPEST_PROVIDER=openrouter
#   OPENCODE_REAL_BIN=/path/to/real/opencode
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROVIDER="${OPENCODE_CHEAPEST_PROVIDER:-openrouter}"
CONFIG="${OPENCODE_CONFIG:-$HOME/.config/opencode/opencode.jsonc}"
CONFIG_DIR="$(dirname "$CONFIG")"
BIN_DIR="$CONFIG_DIR/bin"
SCRIPT="$BIN_DIR/cheapest-provider.py"
WRAPPER="${OPENCODE_CHEAPEST_WRAPPER:-$HOME/.local/bin/opencode}"

say()  { printf '%s\n' "$*"; }
warn() { printf 'warning: %s\n' "$*" >&2; }
fail() { printf 'error: %s\n' "$*" >&2; exit 1; }

command -v python3 >/dev/null 2>&1 || fail "python3 is required"
python3 -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)' \
    || fail "python3 >= 3.10 is required"

[ -f "$REPO_DIR/cheapest-provider.py" ] || fail "cheapest-provider.py not found next to install.sh"
[ -f "$REPO_DIR/wrapper.sh" ] || fail "wrapper.sh not found next to install.sh"
[ -f "$REPO_DIR/verify.sh" ] || fail "verify.sh not found next to install.sh"

mkdir -p "$BIN_DIR" "$(dirname "$WRAPPER")"

say "installing checker to $SCRIPT"
install -m 0755 "$REPO_DIR/cheapest-provider.py" "$SCRIPT"

if [ -f "$WRAPPER" ] && ! grep -q "cheapest-provider wrapper" "$WRAPPER" 2>/dev/null; then
    backup="$WRAPPER.bak.$(date +%Y%m%d-%H%M%S)"
    cp -p "$WRAPPER" "$backup"
    warn "existing non-wrapper $WRAPPER was backed up to $backup"
fi

say "installing wrapper to $WRAPPER"
python3 - "$REPO_DIR/wrapper.sh" "$WRAPPER" "$SCRIPT" "$CONFIG" <<'PY'
import sys
from pathlib import Path

template, target, script, config = sys.argv[1:5]
text = Path(template).read_text(encoding="utf-8")
text = text.replace("@CHECK@", script).replace("@CONFIG@", config)
Path(target).write_text(text, encoding="utf-8")
PY
chmod 0755 "$WRAPPER"

install -m 0755 "$REPO_DIR/verify.sh" "$BIN_DIR/verify-cheapest-provider.sh"

if [ ! -f "$CONFIG" ]; then
    mkdir -p "$CONFIG_DIR"
    printf '{\n  "$schema": "https://opencode.ai/config.json"\n}\n' > "$CONFIG"
    say "created $CONFIG"
fi

install_path_block() {
    file="$1"
    [ -f "$file" ] || return 0
    if grep -qF "# >>> cheapest-provider wrapper >>>" "$file" 2>/dev/null; then
        return 0
    fi
    cat >> "$file" <<'EOF'

# >>> cheapest-provider wrapper >>>
if [ "${PATH%%:*}" != "$HOME/.local/bin" ]; then
    export PATH="$HOME/.local/bin:$PATH"
fi
# <<< cheapest-provider wrapper <<<
EOF
    say "updated PATH in $file"
}

install_path_block "$HOME/.bashrc"
install_path_block "$HOME/.zshrc"

if [ "$#" -gt 0 ]; then
    for model in "$@"; do
        say "adding model: $model"
        if ! "$SCRIPT" --config "$CONFIG" --provider "$PROVIDER" --add "$model" --top 8; then
            warn "could not add '$model' (offline?); retry later with: $SCRIPT --add '$model'"
        fi
    done
else
    say ""
    say "No models were added."
    say "Add one now:   $SCRIPT --add https://openrouter.ai/<author>/<model>"
    say "Or launch:     opencode   and press [a] in the menu"
fi

say ""
say "Installed:"
say "  checker : $SCRIPT"
say "  wrapper : $WRAPPER"
say "  verify  : $BIN_DIR/verify-cheapest-provider.sh"
say "  config  : $CONFIG"
say ""
say "Usage:"
say "  opencode                              # refresh orders, compare prices, pick a model"
say "  OPENCODE_SKIP_CHEAPEST_CHECK=1 opencode"
say "  $SCRIPT --add <openrouter-url>        # add a model and compare"
say "  $SCRIPT --remove <url-or-slug>         # remove a model and compare"
say "  $SCRIPT --list                         # configured models + cheapest price"
say "  $SCRIPT --probe 2                      # verify actual routing"
say ""
say "Open a new terminal (or run 'source ~/.bashrc') so the wrapper is first in PATH."
