#!/usr/bin/env bash
# Install the cheapest-provider check and the opencode wrapper from this repo.
#
#   ./install.sh                                  # tooling only, no models added
#   ./install.sh https://openrouter.ai/<author>/<model> [...]
#
# Optional overrides:
#   OPENCODE_CONFIG=/path/to/opencode.jsonc
#   OPENCODE_CHEAPEST_PROVIDER=openrouter
#   OPENCODE_CHEAPEST_PYTHON=/path/to/python3.12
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

python_ok() {
    "$1" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null
}

PYTHON="${OPENCODE_CHEAPEST_PYTHON:-}"
if [ -n "$PYTHON" ]; then
    command -v "$PYTHON" >/dev/null 2>&1 || [ -x "$PYTHON" ] || fail "OPENCODE_CHEAPEST_PYTHON not executable: $PYTHON"
    python_ok "$PYTHON" || fail "OPENCODE_CHEAPEST_PYTHON is not Python >= 3.10: $PYTHON"
else
    for candidate in python3 python3.13 python3.12 python3.11 python3.10; do
        if command -v "$candidate" >/dev/null 2>&1 && python_ok "$candidate"; then
            PYTHON="$(command -v "$candidate")"
            break
        fi
    done
fi
[ -n "$PYTHON" ] || fail "python3 >= 3.10 is required (macOS: brew install python@3.12, or set OPENCODE_CHEAPEST_PYTHON)"
[ -f "$REPO_DIR/cheapest-provider.py" ] || fail "cheapest-provider.py not found next to install.sh"
[ -f "$REPO_DIR/wrapper.sh" ] || fail "wrapper.sh not found next to install.sh"
[ -f "$REPO_DIR/verify.sh" ] || fail "verify.sh not found next to install.sh"

mkdir -p "$BIN_DIR" "$(dirname "$WRAPPER")"

say "installing checker to $SCRIPT"
cp "$REPO_DIR/cheapest-provider.py" "$SCRIPT"
chmod 0755 "$SCRIPT"

if [ -f "$WRAPPER" ] && ! grep -q "cheapest-provider wrapper" "$WRAPPER" 2>/dev/null; then
    backup="$WRAPPER.bak.$(date +%Y%m%d-%H%M%S)"
    cp -p "$WRAPPER" "$backup"
    warn "existing non-wrapper $WRAPPER was backed up to $backup"
fi

say "installing wrapper to $WRAPPER"
"$PYTHON" - "$REPO_DIR/wrapper.sh" "$WRAPPER" "$SCRIPT" "$CONFIG" "$PYTHON" <<'PY'
import re
import shlex
import sys
from pathlib import Path

template, target, script, config, python = sys.argv[1:6]
text = Path(template).read_text(encoding="utf-8")
values = {
    "@CHECK@": shlex.quote(script),
    "@CONFIG@": shlex.quote(config),
    "@PYTHON@": shlex.quote(python),
}
text = re.sub(r"@(?:CHECK|CONFIG|PYTHON)@", lambda m: values[m.group(0)], text)
if re.search(r"@(?:CHECK|CONFIG|PYTHON)@", text):
    raise SystemExit("unreplaced placeholder in wrapper template")
Path(target).write_text(text, encoding="utf-8")
PY
chmod 0755 "$WRAPPER"
say "python: $PYTHON"

cp "$REPO_DIR/verify.sh" "$BIN_DIR/verify-cheapest-provider.sh"
chmod 0755 "$BIN_DIR/verify-cheapest-provider.sh"

SHIM="${OPENCODE_CHEAPEST_SHIM:-$HOME/.local/bin/cheapest-provider}"
if [ -f "$SHIM" ] && ! grep -q "cheapest-provider shim" "$SHIM" 2>/dev/null; then
    backup="$SHIM.bak.$(date +%Y%m%d-%H%M%S)"
    cp -p "$SHIM" "$backup"
    warn "existing non-shim $SHIM was backed up to $backup"
fi
mkdir -p "$(dirname "$SHIM")"
"$PYTHON" - "$SHIM" "$SCRIPT" "$PYTHON" <<'PY'
import shlex
import sys
from pathlib import Path

shim, script, python = sys.argv[1:4]
text = (
    "#!/usr/bin/env bash\n"
    "# cheapest-provider shim (installed by install.sh)\n"
    'PYTHON="${OPENCODE_CHEAPEST_PYTHON:-}"\n'
    f'[ -n "$PYTHON" ] || PYTHON={shlex.quote(python)}\n'
    f'exec "$PYTHON" {shlex.quote(script)} "$@"\n'
)
Path(shim).write_text(text, encoding="utf-8")
PY
chmod 0755 "$SHIM"

if [ ! -f "$CONFIG" ]; then
    mkdir -p "$CONFIG_DIR"
    ( umask 077; printf '{\n  "$schema": "https://opencode.ai/config.json"\n}\n' > "$CONFIG" )
    say "created $CONFIG"
fi

install_path_block() {
    file="$1"
    create="${2:-0}"
    if [ ! -f "$file" ] && [ "$create" != "1" ]; then
        return 0
    fi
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

# Update existing rc files; create the login shell's rc when none exist yet
# (fresh macOS accounts often have no ~/.zshrc).
SHELL_NAME="$(basename "${SHELL:-bash}")"
install_path_block "$HOME/.bashrc" "$([ "$SHELL_NAME" = "bash" ] && echo 1 || echo 0)"
install_path_block "$HOME/.zshrc" "$([ "$SHELL_NAME" = "zsh" ] && echo 1 || echo 0)"
if [ -f "$HOME/.bash_profile" ]; then
    install_path_block "$HOME/.bash_profile"
fi
if [ ! -f "$HOME/.bashrc" ] && [ ! -f "$HOME/.zshrc" ] && [ ! -f "$HOME/.bash_profile" ]; then
    install_path_block "$HOME/.profile" 1
fi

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
    say "Add one now:   cheapest-provider --add https://openrouter.ai/<author>/<model>"
    say "Or launch:     opencode   and press [a] in the menu"
fi

say ""
say "Installed:"
say "  checker : $SCRIPT"
say "  command : $SHIM"
say "  wrapper : $WRAPPER"
say "  verify  : $BIN_DIR/verify-cheapest-provider.sh"
say "  config  : $CONFIG"
say ""
say "Usage:"
say "  opencode                              # refresh orders, compare prices, pick a model"
say "  OPENCODE_SKIP_CHEAPEST_CHECK=1 opencode"
say "  cheapest-provider --add <openrouter-url>   # add a model and compare"
say "  cheapest-provider --remove <url-or-slug>   # remove a model and compare"
say "  cheapest-provider --list                   # configured models + cheapest price"
say "  cheapest-provider --probe 2                # verify actual routing"
RC_NAME=""
case "$SHELL_NAME" in
    zsh) RC_NAME=".zshrc" ;;
    bash)
        if [ -f "$HOME/.bashrc" ]; then
            RC_NAME=".bashrc"
        elif [ -f "$HOME/.bash_profile" ]; then
            RC_NAME=".bash_profile"
        fi
        ;;
esac
if [ -z "$RC_NAME" ]; then
    for candidate in .zshrc .bashrc .bash_profile .profile; do
        if [ -f "$HOME/$candidate" ] && grep -qF "# >>> cheapest-provider wrapper >>>" "$HOME/$candidate" 2>/dev/null; then
            RC_NAME="$candidate"
            break
        fi
    done
fi
[ -n "$RC_NAME" ] || RC_NAME=".profile"
say ""
say "Open a new terminal (or run 'source ~/$RC_NAME') so the wrapper is first in PATH."
