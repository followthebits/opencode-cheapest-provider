#!/usr/bin/env bash
# cheapest-provider wrapper: refresh every model's provider order, show the
# price comparison, optionally pick a model for this session, then start OpenCode.
#
# The pick is never persisted: the config file is restored when OpenCode exits.
# Bypass with: OPENCODE_SKIP_CHEAPEST_CHECK=1 opencode
#
# Installed by install.sh with the interpreter and paths filled in.
set -u

SELF="$0"
PYTHON="${OPENCODE_CHEAPEST_PYTHON:-@PYTHON@}"
CHECK="@CHECK@"
CONFIG="@CONFIG@"

check() {
    "$PYTHON" "$CHECK" "$@"
}

# Resolve symlinks without relying on GNU `readlink -f` (missing on macOS).
resolve_path() {
    "$PYTHON" -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$1" 2>/dev/null \
        || python3 -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$1" 2>/dev/null \
        || (cd -P "$(dirname "$1")" 2>/dev/null && printf '%s/%s\n' "$(pwd -P)" "$(basename "$1")") \
        || printf '%s\n' "$1"
}

SELF_REAL="$(resolve_path "$SELF")"
REAL="${OPENCODE_REAL_BIN:-}"
if [ -z "$REAL" ] || [ ! -x "$REAL" ]; then
    REAL=""
    for candidate in "$HOME/.opencode/bin/opencode" /opt/homebrew/bin/opencode \
                     /usr/local/bin/opencode /usr/bin/opencode; do
        if [ -x "$candidate" ] && [ "$(resolve_path "$candidate")" != "$SELF_REAL" ]; then
            REAL="$candidate"
            break
        fi
    done
fi
if [ -z "${REAL:-}" ]; then
    found="$(command -v opencode || true)"
    if [ -n "$found" ] && [ "$(resolve_path "$found")" != "$SELF_REAL" ]; then
        REAL="$found"
    fi
fi
if [ -z "${REAL:-}" ] || [ ! -x "$REAL" ]; then
    echo "opencode binary not found; set OPENCODE_REAL_BIN" >&2
    exit 127
fi

# Only a plain launch (no arguments, or just a directory) runs the check.
run_check=0
if [ -z "${OPENCODE_SKIP_CHEAPEST_CHECK:-}" ]; then
    if [ "$#" -eq 0 ]; then
        run_check=1
    elif [ "$#" -eq 1 ] && [ -d "$1" ]; then
        run_check=1
    fi
fi

restore=""
cleanup() {
    if [ -n "$restore" ] && [ -f "$restore" ]; then
        # Only undo our own edit; another window may have changed the file since.
        if [ -n "${chosen:-}" ] && grep -qF "\"model\": \"$chosen\"" "$CONFIG"; then
            cp -p "$restore" "$CONFIG"
        fi
        rm -f "$restore"
    fi
    restore=""
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM HUP

if [ "$run_check" -eq 1 ] && [ -x "$CHECK" ]; then
    if [ -n "$(check --config "$CONFIG" --list-refs 2>/dev/null | head -n 1)" ]; then
        check --config "$CONFIG" --update-config --top 5 || true
    else
        printf '\nno models configured yet: add one from OpenRouter with [a].\n'
    fi

    if [ -t 0 ] && [ -t 1 ]; then
        chosen=""
        refs=()
        descs=()
        while :; do
            refs=()
            descs=()
            while IFS=$'\t' read -r ref desc; do
                [ -n "$ref" ] || continue
                refs+=("$ref")
                descs+=("$desc")
            done < <(check --config "$CONFIG" --list-refs 2>/dev/null)
            count=${#refs[@]}
            options=""
            i=0
            while [ "$i" -lt "$count" ]; do
                options="${options}[$((i + 1))] ${descs[$i]}   "
                i=$((i + 1))
            done
            if [ "$count" -eq 0 ]; then
                printf '\nno models configured yet: [a] add model   [Enter] start without\n> '
            else
                printf '\nmodel for this session: %s[a] add   [r] remove   [c] charts   [Enter] keep current\n> ' "$options"
            fi
            if ! IFS= read -r answer; then
                answer=""
            fi
            case "$answer" in
                c|C)
                    check --config "$CONFIG" --top 12 --chart all || true
                    continue
                    ;;
                a|A)
                    printf 'OpenRouter model URL or author/model: '
                    if IFS= read -r url && [ -n "$url" ]; then
                        check --config "$CONFIG" --add "$url" --top 5 || true
                    fi
                    continue
                    ;;
                r|R)
                    printf 'remove model [number, URL or author/model]: '
                    if ! IFS= read -r victim; then
                        victim=""
                    fi
                    if [[ "$victim" =~ ^[0-9]+$ ]] && [ "$victim" -ge 1 ] && [ "$victim" -le "$count" ]; then
                        victim="${refs[$((victim - 1))]#*/}"
                    fi
                    if [ -n "$victim" ]; then
                        check --config "$CONFIG" --remove "$victim" --top 5 || true
                    fi
                    continue
                    ;;
                "")
                    break
                    ;;
                *)
                    if [[ "$answer" =~ ^[0-9]+$ ]] && [ "$answer" -ge 1 ] && [ "$answer" -le "$count" ]; then
                        chosen="${refs[$((answer - 1))]}"
                        break
                    fi
                    printf 'unknown choice: %s\n' "$answer"
                    ;;
            esac
        done

        if [ -n "$chosen" ]; then
            restore="$(mktemp "${TMPDIR:-/tmp}/opencode-jsonc.XXXXXX")" || restore=""
            if [ -n "$restore" ]; then
                cp -p "$CONFIG" "$restore"
                if check --config "$CONFIG" --set-model "$chosen" >/dev/null; then
                    # Let the shared server pick up the default before the TUI starts.
                    "$REAL" reload >/dev/null 2>&1 || true
                else
                    cleanup
                fi
            fi
        fi
    fi
fi

"$REAL" "$@"
status=$?
exit "$status"
