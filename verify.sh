#!/usr/bin/env bash
# Read-only verification of the cheapest-provider setup.
set -euo pipefail

CONFIG="${OPENCODE_CONFIG:-$HOME/.config/opencode/opencode.jsonc}"
SCRIPT="${OPENCODE_CHEAPEST_SCRIPT:-$HOME/.config/opencode/bin/cheapest-provider.py}"

fail() { printf 'FAIL: %s\n' "$*" >&2; exit 1; }
ok()   { printf 'ok:   %s\n' "$*"; }

echo "OpenCode: $(opencode --version 2>/dev/null || echo 'not found')"
echo "Config:   $CONFIG"
echo "Checker:  $SCRIPT"
echo

[ -f "$CONFIG" ] || fail "config not found: $CONFIG"
[ -x "$SCRIPT" ] || fail "checker not found or not executable: $SCRIPT"

python_ok() {
    "$1" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null
}

PYTHON="${OPENCODE_CHEAPEST_PYTHON:-}"
if [ -n "$PYTHON" ]; then
    python_ok "$PYTHON" || fail "OPENCODE_CHEAPEST_PYTHON is not Python >= 3.10: $PYTHON"
else
    for candidate in python3 python3.13 python3.12 python3.11 python3.10; do
        if command -v "$candidate" >/dev/null 2>&1 && python_ok "$candidate"; then
            PYTHON="$(command -v "$candidate")"
            break
        fi
    done
fi
[ -n "$PYTHON" ] || fail "python3 >= 3.10 is required"

"$PYTHON" - "$CONFIG" "$SCRIPT" <<'PY' || fail "config is not valid JSONC or a model lacks an order array"
import importlib.util
import sys
from pathlib import Path

config, script = Path(sys.argv[1]), Path(sys.argv[2])
spec = importlib.util.spec_from_file_location("cheapest_provider", str(script))
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
cfg = module.load_jsonc(config)
tables = [k for k in ("providers", "provider") if k in cfg]
print(f"JSONC valid; provider tables: {', '.join(tables) or 'none'}")

missing = []
for provider_id, pcfg in module.provider_table(cfg).items():
    for model_id, entry in ((pcfg or {}).get("models") or {}).items():
        routing, _ = module.routing_from_entry(entry)
        order = routing.get("order") if isinstance(routing, dict) else None
        print(f"  {provider_id}/{model_id}: order {len(order)} entries" if order
              else f"  {provider_id}/{model_id}: order MISSING")
        if not order:
            missing.append(model_id)
if missing:
    raise SystemExit("models without an order array: " + ", ".join(missing))
PY
ok "config parses and every model has an order"

if [ -z "$("$PYTHON" "$SCRIPT" --config "$CONFIG" --list-refs 2>/dev/null)" ]; then
    ok "no models configured yet (use --add or press [a] in the opencode menu)"
    exit 0
fi

echo
rc=0
"$PYTHON" "$SCRIPT" --config "$CONFIG" --top 8 || rc=$?
echo
if [ "$rc" -eq 0 ]; then
    ok "every configured model matches its weighted cheapest"
elif [ "$rc" -eq 1 ]; then
    fail "a model does NOT match the weighted cheapest (run --update-config)"
else
    fail "price check failed"
fi
