#!/usr/bin/env python3
"""Check which OpenRouter upstream provider is cheapest for a model.

The cost is weighted by the token mix actually seen in local OpenCode
sessions (fresh input / cache read / cache write / output+reasoning),
because for a coding agent cache-read pricing dominates the bill and
OpenRouter's `provider.sort: "price"` only looks at list price.

Works with both OpenCode config shapes:

  V2 (current):  providers.<id>.models.<model>.body.provider
  V1 (deprecated): provider.<id>.models.<model>.options.provider

Data sources:
  * opencode.jsonc  -> model + provider routing options
  * OpenRouter      -> /api/v1/models/<slug>/endpoints (public)
  * opencode.db     -> historical token mix (read-only)
  * auth.json       -> OpenRouter key, only used by --probe

Exit codes: 0 match, 1 mismatch, 2 error.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import time
import unicodedata
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, unquote, urlparse

SCRIPT_DIR = Path(__file__).resolve().parent
CONFIG_DIR = SCRIPT_DIR.parent
DEFAULT_CONFIG = Path(os.environ.get("OPENCODE_CONFIG", CONFIG_DIR / "opencode.jsonc"))
DATA_DIR = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share")) / "opencode"
CACHE_DIR = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "opencode"
DEFAULT_DB = DATA_DIR / "opencode.db"
DEFAULT_AUTH = DATA_DIR / "auth.json"
DEFAULT_MODELS = CACHE_DIR / "models.json"
API_BASE = "https://openrouter.ai/api/v1"
TIER_FLEX = "flex"
TIER_PRIORITY = "priority"
# OpenCode sends max_completion_tokens=256000 for this setup. Endpoints that
# cannot produce that many tokens are removed by OpenRouter before routing.
OPENCODE_MAX_OUTPUT = 256_000
VERSION = "0.3.0"


def safe_text(value) -> str:
    """Sanitize text for terminal output: drop control/format characters."""
    out = []
    for ch in str(value):
        if ch in "\r\n\t":
            out.append(" ")
            continue
        if unicodedata.category(ch) in ("Cc", "Cf"):
            continue
        out.append(ch)
    return "".join(out)


# --------------------------------------------------------------------------
# JSONC
# --------------------------------------------------------------------------

def strip_jsonc(text: str) -> str:
    """Remove // and /* */ comments and trailing commas, preserving strings."""
    out: list[str] = []
    i, n = 0, len(text)
    in_str = False
    esc = False
    while i < n:
        c = text[i]
        if in_str:
            out.append(c)
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
            i += 1
            continue
        if c == '"':
            in_str = True
            out.append(c)
            i += 1
            continue
        if c == "/" and i + 1 < n and text[i + 1] == "/":
            while i < n and text[i] not in "\r\n":
                i += 1
            continue
        if c == "/" and i + 1 < n and text[i + 1] == "*":
            i += 2
            while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                out.append("\n" if text[i] in "\r\n" else " ")
                i += 1
            i += 2
            continue
        out.append(c)
        i += 1

    cleaned = "".join(out)
    out = []
    i, n = 0, len(cleaned)
    in_str = False
    esc = False
    while i < n:
        c = cleaned[i]
        if in_str:
            out.append(c)
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
            i += 1
            continue
        if c == '"':
            in_str = True
            out.append(c)
            i += 1
            continue
        if c == ",":
            j = i + 1
            while j < n and cleaned[j] in " \t\r\n":
                j += 1
            if j < n and cleaned[j] in "}]":
                i += 1
                continue
        out.append(c)
        i += 1
    return "".join(out)


def load_jsonc(path: Path) -> dict:
    return json.loads(strip_jsonc(path.read_text(encoding="utf-8")))


def replace_order_array(text: str, new_order: list[str]) -> str | None:
    """Replace the first top-level `"order": [...]` array, preserving the rest.

    The config is JSONC, so scanner state must ignore strings and comments.
    Returns None when no order array is present.
    """
    i, n = 0, len(text)
    in_line_comment = False
    in_block_comment = False
    while i < n:
        c = text[i]
        if in_line_comment:
            if c in "\r\n":
                in_line_comment = False
            i += 1
            continue
        if in_block_comment:
            if c == "*" and i + 1 < n and text[i + 1] == "/":
                in_block_comment = False
                i += 2
            else:
                i += 1
            continue
        if c == "/" and i + 1 < n and text[i + 1] == "/":
            in_line_comment = True
            i += 2
            continue
        if c == "/" and i + 1 < n and text[i + 1] == "*":
            in_block_comment = True
            i += 2
            continue
        if c != '"':
            i += 1
            continue

        # Parse a JSON string (we are at its opening quote).
        key_start = i
        i += 1
        buf = []
        while i < n:
            ch = text[i]
            if ch == "\\" and i + 1 < n:
                buf.append(text[i:i + 2])
                i += 2
                continue
            if ch == '"':
                i += 1
                break
            buf.append(ch)
            i += 1
        try:
            key = json.loads('"' + "".join(buf) + '"')
        except json.JSONDecodeError:
            continue
        if key != "order":
            continue

        j = i
        while j < n and text[j] in " \t\r\n":
            j += 1
        if j >= n or text[j] != ":":
            continue
        j += 1
        while j < n and text[j] in " \t\r\n":
            j += 1
        if j >= n or text[j] != "[":
            continue

        # Find the matching close bracket.
        start = j
        depth = 1
        j += 1
        in_str = False
        esc = False
        line_comment = False
        block_comment = False
        while j < n and depth:
            ch = text[j]
            if line_comment:
                if ch in "\r\n":
                    line_comment = False
                j += 1
                continue
            if block_comment:
                if ch == "*" and j + 1 < n and text[j + 1] == "/":
                    block_comment = False
                    j += 2
                else:
                    j += 1
                continue
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
                j += 1
                continue
            if ch == '"':
                in_str = True
            elif ch == "/" and j + 1 < n and text[j + 1] == "/":
                line_comment = True
                j += 2
                continue
            elif ch == "/" and j + 1 < n and text[j + 1] == "*":
                block_comment = True
                j += 2
                continue
            elif ch == "[":
                depth += 1
            elif ch == "]":
                depth -= 1
                if depth == 0:
                    end = j
                    break
            j += 1
        else:
            return None

        line_start = text.rfind("\n", 0, key_start) + 1
        indent = text[line_start:key_start]
        if indent.strip():
            indent = ""
        item_indent = indent + "  "
        if new_order:
            body = "[\n" + ",\n".join(f"{item_indent}{json.dumps(item)}" for item in new_order) + f"\n{indent}]"
        else:
            body = "[]"
        return text[:start] + body + text[end + 1:]

    return None


# --------------------------------------------------------------------------
# JSONC token spans (an edit must be scoped to one model object)
# --------------------------------------------------------------------------

def jsonc_tokens(text: str) -> list[tuple[str, str, int, int]]:
    """Tokenize JSONC into (kind, value, start, end). Comments are dropped.

    kind is "str" (decoded value), "p" (punctuation) or "lit" (number/true/...).
    """
    toks: list[tuple[str, str, int, int]] = []
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c in " \t\r\n":
            i += 1
            continue
        if c == "/" and i + 1 < n and text[i + 1] == "/":
            while i < n and text[i] not in "\r\n":
                i += 1
            continue
        if c == "/" and i + 1 < n and text[i + 1] == "*":
            i += 2
            while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                i += 1
            i = min(i + 2, n)
            continue
        if c == '"':
            start = i
            i += 1
            buf = []
            while i < n:
                ch = text[i]
                if ch == "\\" and i + 1 < n:
                    buf.append(text[i:i + 2])
                    i += 2
                    continue
                if ch == '"':
                    i += 1
                    break
                buf.append(ch)
                i += 1
            try:
                value = json.loads('"' + "".join(buf) + '"')
            except json.JSONDecodeError:
                value = "".join(buf)
            toks.append(("str", value, start, i))
            continue
        if c in "{}[]:,":
            toks.append(("p", c, i, i + 1))
            i += 1
            continue
        start = i
        while i < n and text[i] not in ' \t\r\n{}[]:,"':
            i += 1
        if i == start:
            i += 1
        toks.append(("lit", text[start:i], start, i))
    return toks


def _matching(toks, i: int) -> int:
    """Index of the token closing the bracket at toks[i]."""
    opener = toks[i][1]
    closer = {"{": "}", "[": "]"}[opener]
    depth = 0
    while i < len(toks):
        if toks[i][0] == "p":
            if toks[i][1] == opener:
                depth += 1
            elif toks[i][1] == closer:
                depth -= 1
                if depth == 0:
                    return i
        i += 1
    raise RuntimeError("unbalanced JSONC")


def _member_span(toks, obj_idx: int, key: str) -> tuple[int, int] | None:
    """Return (value_start_tok, value_end_tok) for `key` in the object at obj_idx."""
    if obj_idx >= len(toks) or toks[obj_idx][1] != "{":
        return None
    i = obj_idx + 1
    while i < len(toks):
        if toks[i][0] == "p" and toks[i][1] == "}":
            return None
        if toks[i][0] != "str":
            i += 1
            continue
        name = toks[i][1]
        j = i + 1
        if j >= len(toks) or toks[j][1] != ":":
            i += 1
            continue
        j += 1
        if j >= len(toks):
            return None
        if toks[j][0] == "p" and toks[j][1] in "{[":
            end = _matching(toks, j)
        else:
            end = j
        if name == key:
            return j, end
        i = end + 1
    return None


def _object_member(toks, obj_idx: int, key: str) -> tuple[int, int] | None:
    """Return (open_tok, close_tok) when `key` maps to an object."""
    span = _member_span(toks, obj_idx, key)
    if not span:
        return None
    j, _ = span
    if toks[j][0] == "p" and toks[j][1] == "{":
        return j, _matching(toks, j)
    return None


def _object_path(toks, obj_idx: int, keys: tuple[str, ...]) -> tuple[int, int] | None:
    cur = obj_idx
    for key in keys:
        span = _object_member(toks, cur, key)
        if not span:
            return None
        cur = span[0]
    return cur, _matching(toks, cur)


def model_object_span(text: str, provider_id: str, model_id: str) -> tuple[int, int] | None:
    """Character span of the `{...}` object that defines one model entry."""
    toks = jsonc_tokens(text)
    if not toks or toks[0][1] != "{":
        return None
    for table in ("providers", "provider"):
        span = _object_path(toks, 0, (table, provider_id, "models", model_id))
        if span:
            return toks[span[0]][2], toks[span[1]][3]
    return None


def _line_indent(text: str, pos: int) -> str:
    start = text.rfind("\n", 0, pos) + 1
    prefix = text[start:pos]
    return prefix if not prefix.strip() else ""


def _child_indent(text: str, obj_start: int, obj_end: int) -> str:
    nl = text.find("\n", obj_start)
    if nl != -1 and nl < obj_end:
        k = nl + 1
        while k < obj_end and text[k] in " \t":
            k += 1
        return text[nl + 1:k]
    # Object starts and ends on one line: indent children relative to the line.
    line_start = text.rfind("\n", 0, obj_start) + 1
    prefix = text[line_start:obj_start]
    lead = prefix[:len(prefix) - len(prefix.lstrip())]
    return lead + "  "


def _json_member(key: str, value, indent: str) -> str:
    body = json.dumps(value, indent=2).replace("\n", "\n" + indent)
    return f"{json.dumps(key)}: {body}"


def _insert_member(text: str, obj_start: int, obj_end: int, member: str, indent: str) -> str:
    """Insert an already formatted member as the first entry of an object."""
    inner = text[obj_start + 1:obj_end]
    if not strip_jsonc(inner).strip():
        line_start = text.rfind("\n", 0, obj_start) + 1
        prefix = text[line_start:obj_start]
        outer = prefix[:len(prefix) - len(prefix.lstrip())]
        return text[:obj_start + 1] + "\n" + indent + member + "\n" + outer + text[obj_end:]
    return text[:obj_start + 1] + "\n" + indent + member + "," + text[obj_start + 1:]


def insert_provider_order(block: str, new_order: list[str]) -> str | None:
    """Add a routing order array to a model block that has none."""
    toks = jsonc_tokens(block)
    if not toks or toks[0][1] != "{":
        return None
    routing = {"order": new_order, "allow_fallbacks": True, "require_parameters": True}
    span = _object_path(toks, 0, ("body", "provider"))
    if span:
        start, end = toks[span[0]][2], toks[span[1]][2]
        indent = _child_indent(block, start, end)
        return _insert_member(block, start, end, _json_member("order", new_order, indent), indent)
    span = _object_path(toks, 0, ("body",))
    if span:
        start, end = toks[span[0]][2], toks[span[1]][2]
        indent = _child_indent(block, start, end)
        return _insert_member(block, start, end, _json_member("provider", routing, indent), indent)
    start, end = toks[0][2], toks[_matching(toks, 0)][2]
    indent = _child_indent(block, start, end)
    return _insert_member(block, start, end, _json_member("body", {"provider": routing}, indent), indent)


def _file_mode(path: Path, default: int = 0o600) -> int:
    try:
        return path.stat().st_mode & 0o7777
    except OSError:
        return default


def _write_atomic(path: Path, text: str, mode: int | None = None) -> None:
    """Write text via a secure temp file in the same directory, then replace."""
    if mode is None:
        mode = _file_mode(path)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    tmp = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fd = -1
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        if fd != -1:
            os.close(fd)
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def update_order_in_config(path: Path, updates) -> dict[str, bool]:
    """Rewrite one order array per model. `updates` is [(provider, model, order)].

    Returns {model_id: changed}. Comments and unrelated formatting survive.
    """
    text = path.read_text(encoding="utf-8")
    original = text
    changed: dict[str, bool] = {}
    for provider_id, model_id, new_order in updates:
        span = model_object_span(text, provider_id, model_id)
        if span is None:
            raise RuntimeError(
                f"model {model_id!r} not found under {provider_id!r} in {path}; "
                "add the model entry first"
            )
        start, end = span
        block = text[start:end]
        updated = replace_order_array(block, new_order)
        if updated is None:
            updated = insert_provider_order(block, new_order)
        if updated is None:
            raise RuntimeError(
                f'no "order" array and no body/provider object for {model_id!r}; '
                "add one manually (see --emit-order)"
            )
        changed[model_id] = changed.get(model_id, False) or updated != block
        text = text[:start] + updated + text[end:]

    if text != original:
        _write_atomic(path, text)
    return changed


def set_default_model(path: Path, ref: str) -> bool:
    """Set the top-level `model` default, preserving comments and layout."""
    text = path.read_text(encoding="utf-8")
    toks = jsonc_tokens(text)
    if not toks or toks[0][1] != "{":
        raise RuntimeError(f"{path} is not a JSON object")
    span = _member_span(toks, 0, "model")
    if span:
        start, end = toks[span[0]][2], toks[span[1]][3]
        if toks[span[0]][0] == "str" and toks[span[0]][1] == ref:
            return False
        updated = text[:start] + json.dumps(ref) + text[end:]
    else:
        root_close = _matching(toks, 0)
        root_start, root_end = toks[0][2], toks[root_close][2]
        indent = _child_indent(text, root_start, root_end)
        updated = _insert_member(text, root_start, root_end, f'"model": {json.dumps(ref)}', indent)
    if updated == text:
        return False
    _write_atomic(path, updated)
    return True


# --------------------------------------------------------------------------
# Adding / removing models
# --------------------------------------------------------------------------

OPENROUTER_HOSTS = {"openrouter.ai", "www.openrouter.ai"}
MODEL_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]*$")


def parse_model_slug(value: str, provider: str = "openrouter") -> str:
    """Accept an openrouter.ai URL or a bare `author/model` slug."""
    raw = value.strip()
    if not raw:
        raise RuntimeError("empty model URL/slug")
    parsed = None
    first_seg = raw.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0].lower()
    if "://" in raw:
        parsed = urlparse(raw)
        if parsed.scheme.lower() != "https":
            raise RuntimeError(f"expected an https://openrouter.ai URL, got: {value}")
    elif "." in first_seg:
        # scheme-less URL such as openrouter.ai/<author>/<model>
        parsed = urlparse("https://" + raw)
    if parsed is not None:
        if parsed.username is not None or parsed.password is not None:
            raise RuntimeError(f"unexpected credentials in OpenRouter URL: {value}")
        host = (parsed.hostname or "").lower()
        if host not in OPENROUTER_HOSTS:
            raise RuntimeError(f"expected an openrouter.ai URL, got: {value}")
        try:
            port = parsed.port
        except ValueError:
            raise RuntimeError(f"invalid port in OpenRouter URL: {value}")
        if port not in (None, 443):
            raise RuntimeError(f"unexpected port in OpenRouter URL: {value}")
        raw_path = parsed.path
    else:
        raw_path = raw.split("?", 1)[0].split("#", 1)[0]

    parts: list[str] = []
    for segment in raw_path.strip("/").split("/"):
        if not segment:
            continue
        decoded = unquote(segment)
        if (
            not decoded
            or decoded in {".", ".."}
            or any(ch in decoded for ch in "/\\")
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in decoded)
        ):
            raise RuntimeError(f"invalid OpenRouter model slug in {value!r}")
        parts.append(decoded)
    while parts and parts[0].lower() in {"api", "v1", "models", "model"}:
        parts.pop(0)
    while parts and parts[-1].lower() in {"providers", "endpoints", "api", "chat"}:
        parts.pop()
    if len(parts) < 2:
        raise RuntimeError(
            f"could not find an OpenRouter model slug in {value!r}; "
            "expected e.g. https://openrouter.ai/<author>/<model>"
        )
    author, model = parts[0], parts[1]
    if not MODEL_SEGMENT_RE.match(author) or not MODEL_SEGMENT_RE.match(model):
        raise RuntimeError(f"invalid OpenRouter model slug in {value!r}")
    return f"{author}/{model}"


def display_name_for(slug: str) -> str:
    tail = slug.rsplit("/", 1)[-1]
    parts = [segment.capitalize() for segment in tail.split("-")]
    name = "-".join(parts)
    return name.replace("Deepseek", "DeepSeek")


def backup_config(path: Path) -> Path | None:
    if not path.exists():
        return None
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    mode = _file_mode(path)
    data = path.read_bytes()
    n = 0
    while True:
        suffix = f"-{n}" if n else ""
        backup = path.with_name(f"{path.name}.bak.{stamp}{suffix}")
        try:
            fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            break
        except FileExistsError:
            n += 1
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(backup, mode)
    except BaseException:
        try:
            backup.unlink()
        except OSError:
            pass
        raise
    return backup


def _models_span(toks, provider_id: str):
    for table in ("providers", "provider"):
        span = _object_path(toks, 0, (table, provider_id, "models"))
        if span:
            return span
    return None


def _member_full_span(toks, obj_idx: int, key: str) -> tuple[int, int] | None:
    """Return (key_token_idx, value_end_token_idx) for `key` in the object."""
    if obj_idx >= len(toks) or toks[obj_idx][1] != "{":
        return None
    i = obj_idx + 1
    while i < len(toks):
        if toks[i][0] == "p" and toks[i][1] == "}":
            return None
        if toks[i][0] != "str":
            i += 1
            continue
        name = toks[i][1]
        j = i + 1
        if j >= len(toks) or toks[j][1] != ":":
            i += 1
            continue
        j += 1
        if j >= len(toks):
            return None
        if toks[j][0] == "p" and toks[j][1] in "{[":
            end = _matching(toks, j)
        else:
            end = j
        if name == key:
            return i, end
        i = end + 1
    return None


def _serialize_member(key: str, value, indent: str) -> str:
    rendered = json.dumps(value, indent=2).replace("\n", "\n" + indent)
    return f"{json.dumps(key)}: {rendered}"


def append_member(text: str, obj_start: int, obj_end: int, member: str, indent: str) -> str:
    """Append a formatted member to the object at [obj_start, obj_end]."""
    if not strip_jsonc(text[obj_start + 1:obj_end]).strip():
        return _insert_member(text, obj_start, obj_end, member, indent)
    pos = len(text[:obj_end].rstrip())
    if text[pos - 1] == ",":
        return text[:pos] + "\n" + indent + member + text[pos:]
    return text[:pos] + ",\n" + indent + member + text[pos:]


PROVIDER_DISPLAY = {"openrouter": "OpenRouter"}


def _ensure_models_table(text: str, provider_id: str) -> str:
    """Create a missing providers.<id>.models path with minimal insertions."""
    for _ in range(4):
        toks = jsonc_tokens(text)
        if not toks or toks[0][1] != "{":
            raise RuntimeError("config root is not a JSON object")
        if _models_span(toks, provider_id):
            return text
        table = None
        for table_name in ("providers", "provider"):
            span = _object_member(toks, 0, table_name)
            if span:
                table = span
                break
        provider_name = PROVIDER_DISPLAY.get(provider_id, provider_id.capitalize())
        if table is None:
            root_close = _matching(toks, 0)
            start, end = toks[0][2], toks[root_close][2]
            indent = _child_indent(text, start, end)
            member = _serialize_member(
                "providers",
                {provider_id: {"name": provider_name, "models": {}}},
                indent,
            )
            text = append_member(text, start, end, member, indent)
            continue
        table_open, table_close = table
        provider_span = _object_member(toks, table_open, provider_id)
        if not provider_span:
            start, end = toks[table_open][2], toks[table_close][2]
            indent = _child_indent(text, start, end)
            member = _serialize_member(
                provider_id, {"name": provider_name, "models": {}}, indent
            )
            text = append_member(text, start, end, member, indent)
            continue
        models_span = _object_member(toks, provider_span[0], "models")
        if not models_span:
            start, end = toks[provider_span[0]][2], toks[provider_span[1]][2]
            indent = _child_indent(text, start, end)
            text = append_member(text, start, end, _serialize_member("models", {}, indent), indent)
            continue
        return text
    raise RuntimeError("could not create providers.<id>.models in the config")


def add_model_to_config(path: Path, provider_id: str, slug: str,
                        name: str | None = None, limit: dict | None = None) -> bool:
    """Insert a model entry (comments preserved) with empty routing options."""
    text = path.read_text(encoding="utf-8")
    toks = jsonc_tokens(text)
    if not toks or toks[0][1] != "{":
        raise RuntimeError(f"{path} is not a JSON object")
    text = _ensure_models_table(text, provider_id)
    toks = jsonc_tokens(text)
    span = _models_span(toks, provider_id)
    if not span:
        raise RuntimeError(f"could not find providers.{provider_id}.models in {path}")
    models_idx, models_close = span
    if _member_span(toks, models_idx, slug):
        return False
    models_start, models_end = toks[models_idx][2], toks[models_close][2]
    indent = _child_indent(text, models_start, models_end)
    entry: dict = {"name": name or display_name_for(slug)}
    if limit:
        entry["limit"] = limit
    entry["body"] = {
        "provider": {
            "order": [],
            "allow_fallbacks": True,
            "require_parameters": True,
        }
    }
    member = _serialize_member(slug, entry, indent)
    updated = append_member(text, models_start, models_end, member, indent)
    backup_config(path)
    _write_atomic(path, updated)
    return True


def remove_model_from_config(path: Path, provider_id: str, slug: str) -> bool:
    """Delete a model entry (comments preserved)."""
    text = path.read_text(encoding="utf-8")
    toks = jsonc_tokens(text)
    if not toks or toks[0][1] != "{":
        raise RuntimeError(f"{path} is not a JSON object")
    span = _models_span(toks, provider_id)
    if not span:
        return False
    models_idx, _ = span
    full = _member_full_span(toks, models_idx, slug)
    if not full:
        return False
    key_idx, val_idx = full
    key_start = toks[key_idx][2]
    val_end = toks[val_idx][3]
    line_start = text.rfind("\n", 0, key_start) + 1
    own_line = not text[line_start:key_start].strip()
    k = val_end
    while k < len(text) and text[k] in " \t":
        k += 1
    if k < len(text) and text[k] == ",":
        end = k + 1
        if own_line:
            nl = text.find("\n", end)
            if nl != -1 and not text[end:nl].strip():
                updated = text[:line_start] + text[nl + 1:]
            else:
                updated = text[:line_start] + text[end:]
        else:
            while end < len(text) and text[end] in " \t":
                end += 1
            updated = text[:key_start] + text[end:]
    else:
        prev = key_start - 1
        while prev >= 0 and text[prev] in " \t\r\n":
            prev -= 1
        if prev >= 0 and text[prev] == ",":
            updated = text[:prev] + text[val_end:]
        elif own_line:
            updated = text[:line_start] + text[val_end:]
        else:
            updated = text[:key_start] + text[val_end:]
    backup_config(path)
    _write_atomic(path, updated)
    return True


def remove_endpoint_cache(cache_dir: Path, model_id: str) -> bool:
    cache = endpoint_cache_path(cache_dir, model_id)
    try:
        cache.unlink()
        return True
    except OSError:
        return False


# --------------------------------------------------------------------------
# Config / model resolution
# --------------------------------------------------------------------------

VARIANT_RE = re.compile(r":(floor|nitro|free|online|thinking)$")


def split_variant(model_id: str) -> tuple[str, str | None]:
    m = VARIANT_RE.search(model_id)
    if not m:
        return model_id, None
    return model_id[: m.start()], m.group(1)


def provider_table(cfg: dict) -> dict:
    """Return the provider map. V2 `providers` wins over deprecated V1 `provider`."""
    return cfg.get("providers") or cfg.get("provider") or {}


def routing_from_entry(entry: dict) -> tuple[dict, str]:
    """Return (openrouter routing options, service tier) from a V2 or V1 entry.

    V2 puts request-body overrides in `body`; V1 put them in `options`.
    """
    entry = entry or {}
    body = entry.get("body") or {}
    options = entry.get("options") or {}
    routing = body.get("provider") or options.get("provider") or {}
    tier = (
        body.get("service_tier")
        or options.get("serviceTier")
        or options.get("service_tier")
        or ""
    )
    return routing if isinstance(routing, dict) else {}, str(tier or "")


def _options_for(entry: dict) -> dict:
    routing, tier = routing_from_entry(entry)
    out: dict = {}
    if routing:
        out["provider"] = routing
    if tier:
        out["serviceTier"] = tier
    return out


def resolve_models(cfg: dict, wanted: list[str] | None, provider: str):
    """Return [(provider_id, model_id, options)] for the models to check.

    With no --model this is every model declared under the provider, in config
    order, so several snapshots of one model are compared against each other.
    """
    providers = provider_table(cfg)

    if wanted:
        out = []
        for model_id in wanted:
            pcfg = providers.get(provider) or {}
            if model_id in (pcfg.get("models") or {}):
                out.append((provider, model_id, _options_for(pcfg["models"][model_id])))
                continue
            for pid, other in providers.items():
                models = (other or {}).get("models") or {}
                if model_id in models:
                    out.append((pid, model_id, _options_for(models[model_id])))
                    break
            else:
                out.append((provider, model_id, {}))
        return out

    pcfg = providers.get(provider) or {}
    models = pcfg.get("models") or {}
    if models:
        return [(provider, model_id, _options_for(models[model_id])) for model_id in models]

    for pid, other in providers.items():
        models = (other or {}).get("models") or {}
        if models:
            return [(pid, model_id, _options_for(models[model_id])) for model_id in models]

    raise SystemExit("no model found in config; pass --model")



# --------------------------------------------------------------------------
# Token mix
# --------------------------------------------------------------------------

# Realistic coding-agent mix measured on DeepSeek V4.1 Flash traffic: most
# tokens are cache reads, fresh input is small, output/reasoning is tiny.
DEFAULT_RATIO = {"input": 0.0393, "cache_read": 0.9547, "cache_write": 0.0, "output": 0.0060}


# OpenCode keeps assistant messages in two places, depending on version/storage:
#   * legacy `message` table:   data.role='assistant', data.providerID, data.modelID
#   * V2 `session_message`:     type='assistant', data.model.providerID, data.model.id
# Both store token counts under data.tokens.*. The helper below reads whichever
# tables exist and exposes one normalized (provider, model, tokens) shape.
_DB_MESSAGE_PART = """
    select json_extract(data, '$.providerID')           as provider,
           json_extract(data, '$.modelID')              as model,
           json_extract(data, '$.tokens.input')         as input,
           json_extract(data, '$.tokens.output')        as output,
           json_extract(data, '$.tokens.reasoning')     as reasoning,
           json_extract(data, '$.tokens.cache.read')    as cr,
           json_extract(data, '$.tokens.cache.write')   as cw
    from message
    where json_extract(data, '$.role') = 'assistant'
"""
_DB_SESSION_MESSAGE_PART = """
    select json_extract(data, '$.model.providerID')     as provider,
           json_extract(data, '$.model.id')             as model,
           json_extract(data, '$.tokens.input')         as input,
           json_extract(data, '$.tokens.output')        as output,
           json_extract(data, '$.tokens.reasoning')     as reasoning,
           json_extract(data, '$.tokens.cache.read')    as cr,
           json_extract(data, '$.tokens.cache.write')   as cw
    from session_message
    where type = 'assistant'
"""


def _db_mix(db_path: Path, provider: str, extra_where: str = "", params: tuple = ()) -> tuple[dict, int]:
    """Aggregate the token mix of matching assistant messages (read-only)."""
    if not db_path.exists():
        return {}, 0
    try:
        db = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=10)
        try:
            tables = {
                row[0]
                for row in db.execute("select name from sqlite_master where type='table'")
            }
            parts = []
            if "message" in tables:
                parts.append(_DB_MESSAGE_PART)
            if "session_message" in tables:
                parts.append(_DB_SESSION_MESSAGE_PART)
            if not parts:
                return {}, 0
            sql = f"""
                select count(*),
                       coalesce(sum(input), 0), coalesce(sum(output), 0),
                       coalesce(sum(reasoning), 0), coalesce(sum(cr), 0),
                       coalesce(sum(cw), 0)
                from (
                    {" union all ".join(parts)}
                )
                where provider = ? {extra_where}
            """
            count, inp, out, reasoning, cache_read, cache_write = db.execute(
                sql, (provider, *params)
            ).fetchone()
        finally:
            db.close()
    except sqlite3.Error as exc:
        print(f"warning: could not read token history: {exc}", file=sys.stderr)
        return {}, 0

    inp = inp or 0
    out = (out or 0) + (reasoning or 0)
    cache_read = cache_read or 0
    cache_write = cache_write or 0
    total = inp + out + cache_read + cache_write
    if not count or total <= 0:
        return {}, 0
    return {
        "input": inp / total,
        "cache_read": cache_read / total,
        "cache_write": cache_write / total,
        "output": out / total,
    }, int(count)


def ratio_from_db(db_path: Path, provider: str, model_id: str | None = None) -> tuple[dict, int]:
    """Return (shares, sample_count) for one model, or the whole provider."""
    if not model_id:
        return _db_mix(db_path, provider)
    base, _ = split_variant(model_id)
    return _db_mix(
        db_path,
        provider,
        "and (model = ? or model = ?)",
        (base, model_id),
    )


def lookup_ratio(db_path: Path, provider: str, model_id: str) -> tuple[dict, int, str]:
    """Exact model first, then other snapshots of the same family.

    Deliberately no provider-wide fallback: a mix from unrelated models (e.g.
    chat models with big outputs) would distort the comparison and can even
    flip which upstream endpoint is cheapest. Without model history the
    caller uses the built-in realistic defaults or a saved override.
    """
    ratio, count = ratio_from_db(db_path, provider, model_id)
    if ratio:
        return ratio, count, model_id

    base, _ = split_variant(model_id)
    family = re.sub(r"-\d{3,4}$", "", base)
    if family != base:
        ratio, count = _db_mix(
            db_path, provider, "and model like ?", (family + "%",)
        )
        if ratio:
            return ratio, count, family + "* (family)"

    return {}, 0, ""


def parse_ratio(value: str) -> dict:
    parts = [float(p) for p in value.replace(",", ":").split(":")]
    if len(parts) == 3:
        parts = [parts[0], parts[1], 0.0, parts[2]]
    if len(parts) != 4:
        raise argparse.ArgumentTypeError("ratio must be IN:CACHE_READ:OUT or IN:CACHE_READ:CACHE_WRITE:OUT")
    total = sum(parts)
    if total <= 0:
        raise argparse.ArgumentTypeError("ratio must sum to a positive value")
    # Accept both fractions and percentages.
    if total > 1.5:
        parts = [p / 100.0 for p in parts]
        total = 1.0
    return {
        "input": parts[0] / total,
        "cache_read": parts[1] / total,
        "cache_write": parts[2] / total,
        "output": parts[3] / total,
    }


def ratio_config_path(config_path: Path | None = None) -> Path:
    override = os.environ.get("OPENCODE_CHEAPEST_RATIO_FILE", "").strip()
    if override:
        return Path(override).expanduser()
    base = config_path.expanduser().parent if config_path else Path(DEFAULT_CONFIG).parent
    return base / "cheapest-provider.json"


def _coerce_ratio(value) -> dict:
    if isinstance(value, dict):
        try:
            ratio = {
                key: float(value.get(key, 0.0))
                for key in ("input", "cache_read", "cache_write", "output")
            }
        except (TypeError, ValueError):
            raise argparse.ArgumentTypeError("ratio values must be numbers")
        total = sum(ratio.values())
        if total <= 0:
            raise argparse.ArgumentTypeError("ratio must sum to a positive value")
        return {key: v / total for key, v in ratio.items()}
    if isinstance(value, list):
        value = ":".join(str(v) for v in value)
    return parse_ratio(str(value))


def save_ratio_override(path: Path, value: str) -> dict:
    try:
        ratio = parse_ratio(value)
    except (argparse.ArgumentTypeError, ValueError) as exc:
        raise RuntimeError(f"invalid ratio {value!r}: {exc}")
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_atomic(path, json.dumps({"ratio": value.strip()}, indent=2) + "\n", mode=0o600)
    return ratio


def load_ratio_override(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"could not read saved ratio {path}: {exc}")
    value = data.get("ratio") if isinstance(data, dict) else data
    if value is None:
        return {}
    try:
        return _coerce_ratio(value)
    except (argparse.ArgumentTypeError, ValueError) as exc:
        raise RuntimeError(f"invalid saved ratio in {path}: {exc}")


# --------------------------------------------------------------------------
# Pricing / overrides
# --------------------------------------------------------------------------

def hhmm(value) -> int:
    """OpenRouter overrides encode UTC time as HHMM integer (1400 = 14:00)."""
    try:
        v = int(value)
    except (TypeError, ValueError):
        return 0
    return (v // 100) * 60 + (v % 100)


def override_matches(ov: dict, now: datetime) -> bool:
    days = ov.get("utc_days")
    if days:
        names = {str(d).lower() for d in days}
        if now.strftime("%A").lower() not in names:
            return False
    start, end = ov.get("utc_start"), ov.get("utc_end")
    if start is None and end is None:
        return True
    minute = now.hour * 60 + now.minute
    s, e = hhmm(start), hhmm(end)
    if s == e:
        return True
    if s < e:
        return s <= minute < e
    return minute >= s or minute < e


def effective_pricing(endpoint: dict, now: datetime) -> dict:
    pricing = dict(endpoint.get("pricing") or {})
    overrides = endpoint.get("overrides") or pricing.pop("overrides", None) or []
    for ov in overrides:
        if override_matches(ov, now):
            for key, val in ov.items():
                if key in ("utc_start", "utc_end", "utc_days"):
                    continue
                if val is not None:
                    pricing[key] = val
            break
    return pricing


def fnum(value) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def normalize_pricing(endpoint: dict, now: datetime) -> dict:
    raw = effective_pricing(endpoint, now)
    prompt = fnum(raw.get("prompt"))
    return {
        "input": prompt,
        # No cache price advertised means no cache discount: charge full input.
        "cache_read": fnum(raw.get("input_cache_read")) or prompt,
        "cache_write": fnum(raw.get("input_cache_write")) or prompt,
        "output": fnum(raw.get("completion")),
        "request": fnum(raw.get("request")),
        "discount": fnum(raw.get("discount")),
        "raw": raw,
    }


def weighted_cost(price: dict, ratio: dict) -> float:
    """Cost in USD per 1M weighted tokens."""
    per_token = (
        ratio["input"] * price["input"]
        + ratio["cache_read"] * price["cache_read"]
        + ratio["cache_write"] * price["cache_write"]
        + ratio["output"] * price["output"]
    )
    return per_token * 1_000_000


# --------------------------------------------------------------------------
# OpenRouter
# --------------------------------------------------------------------------

class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse redirects so credentials cannot be forwarded to another host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise RuntimeError(f"refusing HTTP redirect ({code}) from {req.full_url}")


_HTTP_OPENER = urllib.request.build_opener(_NoRedirectHandler())


def http_json(url: str, data: dict | None = None, key: str | None = None) -> dict:
    headers = {
        "User-Agent": "opencode-cheapest-provider/1.0",
        "HTTP-Referer": "https://opencode.ai",
        "X-OpenRouter-Title": "opencode cheapest-provider check",
    }
    body = None
    if data is not None:
        body = json.dumps(data).encode()
        headers["Content-Type"] = "application/json"
    if key:
        headers["Authorization"] = f"Bearer {key}"
    req = urllib.request.Request(url, data=body, headers=headers, method="POST" if body else "GET")
    try:
        with _HTTP_OPENER.open(req, timeout=30) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        detail = safe_text(exc.read().decode(errors="replace")[:500])
        raise RuntimeError(f"HTTP {exc.code} from {url}: {detail}") from exc


def _endpoints_from(payload: dict) -> list[dict]:
    data = payload.get("data") or payload
    endpoints = data.get("endpoints")
    if endpoints is None:
        raise RuntimeError("unexpected endpoints response (no .data.endpoints)")
    return endpoints


def endpoint_cache_path(cache_dir: Path, model_id: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", model_id)
    return cache_dir / f"cheapest-endpoints-{safe}.json"


def fetch_endpoints(model_id: str, from_file: str | None, cache_dir: Path | None = None,
                    ttl: int = 0, offline: bool = False) -> list[dict]:
    if from_file:
        return _endpoints_from(json.loads(Path(from_file).read_text(encoding="utf-8")))

    cache = endpoint_cache_path(cache_dir, model_id) if cache_dir else None
    if cache and cache.exists():
        fresh = ttl > 0 and (time.time() - cache.stat().st_mtime) < ttl
        if offline or fresh:
            try:
                return _endpoints_from(json.loads(cache.read_text(encoding="utf-8")))
            except (OSError, ValueError, RuntimeError):
                if offline:
                    raise RuntimeError(f"offline and no usable cached endpoints for {model_id}")
    if offline:
        raise RuntimeError(f"offline and no cached endpoints for {model_id}")

    payload = http_json(f"{API_BASE}/models/{quote(model_id, safe='/:')}/endpoints")
    if cache:
        try:
            cache.parent.mkdir(parents=True, exist_ok=True)
            _write_atomic(cache, json.dumps(payload), mode=0o600)
        except OSError:
            pass
    return _endpoints_from(payload)


# --------------------------------------------------------------------------
# Analysis
# --------------------------------------------------------------------------

def endpoint_tier(endpoint: dict) -> str:
    return (endpoint.get("service_tier") or "default").lower()


def endpoint_uptime(endpoint: dict) -> float | None:
    for field in ("uptime_last_1d", "uptime_last_30m", "uptime_last_5m"):
        val = endpoint.get(field)
        if isinstance(val, (int, float)):
            return float(val)
    return None


def endpoint_label(endpoint: dict) -> str:
    provider = safe_text(endpoint.get("provider_name"))
    tag = safe_text(endpoint.get("tag") or endpoint.get("name"))
    return f"{provider} [{tag}]"


def model_output_limit(path: Path, provider: str, model_id: str) -> int:
    """Read the model's declared output limit from OpenCode's models cache."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        models = ((data.get(provider) or {}).get("models") or {})
        base, _ = split_variant(model_id)
        entry = models.get(model_id) or models.get(base) or {}
        return int((entry.get("limit") or {}).get("output") or 0)
    except (OSError, ValueError, TypeError):
        return 0


def analyze(endpoints, now, ratio, min_uptime, min_context, min_max_output,
            required_params, include_flex, allow_priority, allowed_quants=None):
    allowed_tiers = {"default"}
    if include_flex:
        allowed_tiers.add(TIER_FLEX)
    if allow_priority:
        allowed_tiers.add(TIER_PRIORITY)

    rows, skipped = [], {"tier": 0, "uptime": 0, "params": 0, "context": 0,
                         "status": 0, "max_output": 0, "quant": 0}
    for ep in endpoints:
        if ep.get("status", 0) not in (0, None):
            skipped["status"] += 1
            continue
        tier = endpoint_tier(ep)
        if tier not in allowed_tiers:
            skipped["tier"] += 1
            continue
        if allowed_quants:
            quant = str(ep.get("quantization") or "unknown").lower()
            if quant not in allowed_quants:
                skipped["quant"] += 1
                continue
        up = endpoint_uptime(ep)
        if min_uptime is not None and up is not None and up < min_uptime:
            skipped["uptime"] += 1
            continue
        if min_context and (ep.get("context_length") or 0) < min_context:
            skipped["context"] += 1
            continue
        max_out = ep.get("max_completion_tokens")
        if min_max_output and isinstance(max_out, (int, float)) and max_out < min_max_output:
            skipped["max_output"] += 1
            continue
        params = set(ep.get("supported_parameters") or [])
        if required_params and not set(required_params) <= params:
            skipped["params"] += 1
            continue
        price = normalize_pricing(ep, now)
        rows.append({
            "endpoint": ep,
            "provider": ep.get("provider_name"),
            "tag": ep.get("tag") or ep.get("name"),
            "tier": tier,
            "quant": ep.get("quantization"),
            "uptime": up,
            "price": price,
            "weighted": weighted_cost(price, ratio),
            "list_price": (price["input"] + price["output"]) * 1_000_000,
            "context": ep.get("context_length"),
            "params": params,
        })
    rows.sort(key=lambda r: (r["weighted"], -(r["uptime"] or 0)))
    return rows, skipped


def slug_matches(slug: str, row: dict) -> bool:
    """Match an endpoint slug the way OpenRouter does.

    A base slug matches variants/regions below it, but a slug that stops
    before a tier segment never matches a tier endpoint.
    """
    tag = row.get("tag") or ""
    if tag == slug:
        return True
    if not tag.startswith(slug + "/"):
        return False
    if row["tier"] in (TIER_FLEX, TIER_PRIORITY, "ultrafast") and slug.split("/")[-1] != row["tier"]:
        return False
    return True


def config_pick(rows, model_variant: str | None, options: dict):
    """Approximate which endpoint the current config would try first."""
    provider_opts = options.get("provider") or {}
    sort = provider_opts.get("sort")
    service_tier = (options.get("serviceTier") or options.get("service_tier") or "").lower()

    order = provider_opts.get("order")
    if isinstance(order, list) and order:
        for slug in order:
            matches = [r for r in rows if slug_matches(str(slug), r)]
            if matches:
                return matches[0]
        return None

    if service_tier == TIER_FLEX:
        pool = [r for r in rows if r["tier"] == TIER_FLEX]
        return min(pool, key=lambda r: r["price"]["input"]) if pool else None
    if service_tier in ("priority", "fast"):
        pool = [r for r in rows if r["tier"] == TIER_PRIORITY]
        return min(pool, key=lambda r: r["price"]["input"]) if pool else None

    flex_ok = model_variant == "floor"
    prio_ok = model_variant == "nitro"
    pool = [
        r for r in rows
        if r["tier"] == "default"
        or (r["tier"] == TIER_FLEX and flex_ok)
        or (r["tier"] == TIER_PRIORITY and prio_ok)
    ]
    if sort == "price" or model_variant in ("floor", "nitro"):
        # Observed behavior: sort=price ranks by input-token price only.
        # (A provider with the cheapest input wins even when its output is
        # far more expensive, which is why this check exists.)
        return min(pool, key=lambda r: (r["price"]["input"], r["weighted"])) if pool else None
    if sort in ("throughput", "latency"):
        return None  # cannot infer without live metrics
    return None  # default routing: effective price, not predictable offline


def fmt_uptime(value: float | None) -> str:
    return "--" if value is None else f"{value:.1f}%"


def fmt_pct(value: float) -> str:
    return f"{value * 100:.2f}%"


def print_table(rows, best, pick, top, skipped, ratio, count, args, source=None):
    header = (
        f"{'#':>2}  {'provider':<18} {'tier':<8} {'quant':<7} "
        f"{'in $/M':>8} {'cache $/M':>10} {'out $/M':>8} {'weighted':>10} {'uptime':>8}  endpoint"
    )
    print(header)
    print("-" * len(header))
    for i, r in enumerate(rows[:top], 1):
        mark = " " if r is not best else "*"
        chosen = " <-- config" if r is pick else ""
        provider = safe_text(r["provider"])
        tier = safe_text(r["tier"])
        quant = safe_text(r["quant"] or "-")
        tag = safe_text(r["tag"])
        print(
            f"{i:>2}{mark} {provider[:18]:<18} {tier:<8} {quant:<7} "
            f"{r['price']['input'] * 1e6:>8.4f} {r['price']['cache_read'] * 1e6:>10.5f} "
            f"{r['price']['output'] * 1e6:>8.3f} {r['weighted']:>10.5f} "
            f"{fmt_uptime(r['uptime']):>8}  {tag}{chosen}"
        )
    if len(rows) > top:
        print(f"  ... {len(rows) - top} more")

    if skipped:
        print("filtered: " + ", ".join(f"{k}={v}" for k, v in skipped.items() if v))

    if source:
        source_text = safe_text(source)
        label = f"{count} messages, {source_text}" if count else source_text
    else:
        label = f"{count} messages" if count else "fallback defaults"
    print(
        f"ratio ({label}): input {fmt_pct(ratio['input'])} | "
        f"cache read {fmt_pct(ratio['cache_read'])} | "
        f"cache write {fmt_pct(ratio['cache_write'])} | "
        f"output {fmt_pct(ratio['output'])}"
    )


# --------------------------------------------------------------------------
# Terminal charts
# --------------------------------------------------------------------------

ANSI_RESET = "\x1b[0m"
PALETTE = {
    "green": 40,
    "yellow": 220,
    "orange": 208,
    "red": 196,
    "blue": 33,
    "cyan": 51,
    "magenta": 201,
    "grey": 244,
}


def paint(text: str, name: str, enabled: bool) -> str:
    if not enabled or not text:
        return text
    return f"\x1b[38;5;{PALETTE[name]}m{text}{ANSI_RESET}"


def term_width() -> int:
    try:
        return shutil.get_terminal_size((100, 24)).columns
    except OSError:
        return 100


def bar_width(args) -> int:
    if args.bar_width:
        return max(10, args.bar_width)
    return max(16, min(44, term_width() - 56))


def cost_color(weighted: float, best: float) -> str:
    if best <= 0:
        return "grey"
    factor = weighted / best
    if factor <= 1.10:
        return "green"
    if factor <= 1.50:
        return "yellow"
    if factor <= 2.00:
        return "orange"
    return "red"


def draw_bar(value: float, worst: float, width: int, ascii_mode: bool = False,
             best: float = 0.0) -> str:
    """One horizontal bar. Near-identical prices get a zoomed scale."""
    if width <= 0:
        return ""
    if best and worst > best and worst / best <= 1.6:
        frac = 0.5 + 0.5 * (value - best) / (worst - best)
    else:
        frac = 0.0 if worst <= 0 else value / worst
    frac = max(0.0, min(1.0, frac))
    total = frac * width
    full = int(total)
    if ascii_mode:
        return ("#" * int(round(total))).ljust(width)
    eighth = int(round((total - full) * 8))
    partial = " ▏▎▍▌▋▊▉█"
    out = "█" * full
    if full < width and eighth:
        out += partial[eighth]
    return out.ljust(width)


def zoomed(best: float, worst: float) -> bool:
    return best > 0 and worst > best and worst / best <= 1.6


def allocate(width: int, shares: list[float]) -> list[int]:
    """Split `width` cells across shares, largest remainder first."""
    raw = [max(0.0, s) * width for s in shares]
    cells = [int(v) for v in raw]
    leftover = width - sum(cells)
    order = sorted(range(len(raw)), key=lambda i: raw[i] - cells[i], reverse=True)
    for i in order[:max(0, leftover)]:
        cells[i] += 1
    return cells


def descriptor(model_id: str) -> str:
    """Short label: the snapshot date, e.g. 1017 or 1214."""
    match = re.search(r"-(\d{4})$", split_variant(model_id)[0])
    return match.group(1) if match else split_variant(model_id)[0].rsplit("/", 1)[-1]


def chart_weighted(result: dict, top: int, width: int, color: bool, ascii_mode: bool) -> None:
    rows = result["rows"][:top]
    if not rows:
        return
    best = result["best"]["weighted"]
    worst = max(r["weighted"] for r in rows) or 1.0
    zoom = " (bars zoomed)" if zoomed(best, worst) else ""
    print(f"  weighted $/M  (lower is better){zoom}")
    for i, r in enumerate(rows, 1):
        mark = "*" if r is result["best"] else " "
        chosen = (" <-" if ascii_mode else " ◀") if r is result["pick"] else ""
        name = f"{safe_text(r['provider'])} [{safe_text(r['tag'])}]"
        if len(name) > 34:
            name = name[:33] + "…"
        bar = paint(draw_bar(r["weighted"], worst, width, ascii_mode, best),
                    cost_color(r["weighted"], best), color)
        print(f"  {i:>2}{mark} {name:<34} {bar} {r['weighted']:.5f}{chosen}")


def chart_stack(result: dict, top: int, width: int, color: bool, ascii_mode: bool) -> None:
    """Stacked bars show why an endpoint is cheap (input vs cache vs output)."""
    rows = result["rows"][:top]
    if not rows:
        return
    ratio = result["ratio"]
    parts = (
        ("input", "input", "blue", "i"),
        ("cache", "cache read", "cyan", "c"),
        ("cache write", "cache write", "magenta", "w"),
        ("output", "output", "yellow", "o"),
    )
    print("  cost composition  (share of weighted $)")
    for i, r in enumerate(rows, 1):
        price = r["price"]
        values = (
            ratio["input"] * price["input"],
            ratio["cache_read"] * price["cache_read"],
            ratio["cache_write"] * price["cache_write"],
            ratio["output"] * price["output"],
        )
        total = sum(values) or 1.0
        shares = [v / total for v in values]
        cells = allocate(width, shares)
        drawn = []
        for (key, _, colour, letter), cell in zip(parts, cells):
            if cell <= 0:
                continue
            glyph = letter if (ascii_mode or not color) else "█"
            drawn.append(paint(glyph * cell, colour, color))
        name = f"{safe_text(r['provider'])} [{safe_text(r['tag'])}]"
        if len(name) > 28:
            name = name[:27] + "…"
        detail = "  ".join(
            f"{label} {share * 100:.0f}%"
            for (_, label, _, _), share in zip(parts, shares)
            if share >= 0.005
        )
        print(f"  {i:>2} {name:<28} {''.join(drawn)}  {detail}")


def render_comparison(results: list[dict], color: bool) -> None:
    base = results[0]
    base_weighted = base["best"]["weighted"] or 1.0
    header = (
        f"  {'model':<6} {'cheapest endpoint':<34} {'weighted':>9} "
        f"{'in $/M':>7} {'cache $/M':>9} {'out $/M':>7} {'eps':>4} {'verdict':>8} {'vs base':>9}"
    )
    print("model comparison")
    print(header)
    print("  " + "-" * (len(header) - 2))
    for r in results:
        label = safe_text(descriptor(r["model_id"]))
        cheapest = f"{safe_text(r['best']['provider'])} [{safe_text(r['best']['tag'])}]"
        if len(cheapest) > 34:
            cheapest = cheapest[:33] + "…"
        price = r["best"]["price"]
        verdict = {True: "match", False: "MISMATCH", None: "unknown"}[r["verdict"]]
        verdict_colour = "green" if r["verdict"] is True else "red" if r["verdict"] is False else "grey"
        delta_text = ""
        delta_colour = "grey"
        if r is not base:
            pct = (r["best"]["weighted"] / base_weighted - 1) * 100
            delta_text = f"{pct:+.1f}%"
            delta_colour = "green" if pct < -0.05 else "red" if pct > 0.05 else "grey"
        verdict_painted = paint(verdict.rjust(8), verdict_colour, color)
        print(
            f"  {label:<6} {cheapest:<34} {r['best']['weighted']:>9.5f} "
            f"{price['input'] * 1e6:>7.4f} {price['cache_read'] * 1e6:>9.5f} "
            f"{price['output'] * 1e6:>7.3f} {len(r['rows']):>4} {verdict_painted} "
            f"{paint(delta_text.rjust(9), delta_colour, color)}"
        )


def comparison_json(results: list[dict]) -> dict:
    base = results[0]
    base_weighted = base["best"]["weighted"] or 1.0
    return {
        "baseline": base["model_id"],
        "models": [
            {
                "model": r["model_id"],
                "descriptor": descriptor(r["model_id"]),
                "cheapest": r["best"]["tag"],
                "weighted_per_million": r["best"]["weighted"],
                "delta_pct_vs_baseline": None if r is base else round(
                    (r["best"]["weighted"] / base_weighted - 1) * 100, 2
                ),
                "endpoints": len(r["rows"]),
            }
            for r in results
        ],
    }


def percent_diff(new: float, base: float) -> float:
    return (new / base - 1) * 100 if base else 0.0


def chart_duel(results: list[dict], width: int, color: bool, ascii_mode: bool) -> None:
    """One bar per model: total weighted cost of its cheapest endpoint."""
    if not results:
        return
    best = min(r["best"]["weighted"] for r in results)
    worst = max(r["best"]["weighted"] for r in results)
    base = results[0]
    labels = [safe_text(descriptor(r["model_id"])) for r in results]
    pad = max(len(label) for label in labels)
    print("cheapest cost, weighted $/M (lower is better)")
    for r, label in zip(results, labels):
        w = r["best"]["weighted"]
        cheapest = abs(w - best) < 1e-12
        colour = "green" if cheapest else "grey"
        bar = paint(draw_bar(w, worst, width, ascii_mode, best), colour, color)
        delta = ""
        if r is not base:
            pct = percent_diff(w, base["best"]["weighted"])
            if abs(pct) >= 0.05:
                delta = paint(f"{pct:+.1f}%".rjust(8), "green" if pct < 0 else "red", color)
        tag = f"  {safe_text(r['best']['provider'])} [{safe_text(r['best']['tag'])}]"
        print(f"  {label:<{pad}}  {bar}  {w:.5f}{tag}  {delta}".rstrip())

    if len(results) > 1:
        print()
        cheapest = min(results, key=lambda r: r["best"]["weighted"])
        for r in results:
            if r is cheapest:
                continue
            pct = percent_diff(cheapest["best"]["weighted"], r["best"]["weighted"])
            a = safe_text(descriptor(cheapest["model_id"]))
            b = safe_text(descriptor(r["model_id"]))
            if abs(pct) < 0.05:
                print(f"  {a} and {b} cost the same at your token mix.")
            elif pct < 0:
                print(f"  {a} is {-pct:.1f}% cheaper than {b} at your token mix.")
            else:
                print(f"  {a} is {pct:.1f}% more expensive than {b} at your token mix.")


def chosen_charts(args, multi: bool) -> set[str]:
    spec = (args.chart or "auto").strip().lower()
    if spec == "auto":
        return {"duel"} if multi else set()
    if spec in ("", "none", "off"):
        return set()
    if spec == "all":
        return {"duel", "compare", "weighted", "stack"}
    return {p for p in re.split(r"[,\s]+", spec) if p}


def compute_verdict(pick, best, min_uptime) -> bool | None:
    if pick is None:
        return None
    if pick is best:
        return True
    if abs(best["weighted"] - pick["weighted"]) < 1e-12 and (
        pick["uptime"] is None or min_uptime is None or pick["uptime"] >= min_uptime
    ):
        return True
    return False


def print_result_lines(result: dict, args) -> None:
    """Cheapest / config pick / verdict / order lines for one model."""
    best = result["best"]
    best_no_flex = result["best_no_flex"]
    pick = result["pick"]
    if result["max_output"]:
        print(f"routing constraint: max_completion_tokens >= {result['max_output']:,}")
    print(f"cheapest overall:        {endpoint_label(best['endpoint'])}  ${best['weighted']:.5f}/M")
    if best_no_flex and best_no_flex is not best:
        print(f"cheapest without flex:   {endpoint_label(best_no_flex['endpoint'])}  ${best_no_flex['weighted']:.5f}/M")
    if pick:
        pick_kind = "ordered" if (result["options"].get("provider") or {}).get("order") else "input-price approx"
        print(f"config would pick:       {endpoint_label(pick['endpoint'])}  ${pick['weighted']:.5f}/M ({pick_kind})")
        if pick["uptime"] is not None and args.min_uptime > 0 and pick["uptime"] < args.min_uptime:
            print(f"warning: its uptime ({pick['uptime']:.1f}%) is below --min-uptime {args.min_uptime:g}%")
    elif result["variant"] or result["service_tier"]:
        print("config would pick:       unknown (no sort configured)")
    else:
        print("config would pick:       OpenRouter default routing (effective price; not deterministic)")

    verdict = result["verdict"]
    if verdict is True:
        print("verdict: config matches the weighted cheapest under its tier policy.")
    elif verdict is False:
        if pick and pick["uptime"] is not None and args.min_uptime > 0 and pick["uptime"] < args.min_uptime:
            print(
                f"verdict: MISMATCH - config picks {endpoint_label(pick['endpoint'])} but its "
                f"uptime ({pick['uptime']:.1f}%) is below --min-uptime {args.min_uptime:g}%; "
                f"cheapest reliable is {endpoint_label(best['endpoint'])}."
            )
        elif pick:
            delta = (pick["weighted"] / best["weighted"] - 1) * 100 if best["weighted"] else 0
            print(f"verdict: MISMATCH - config picks a provider {delta:+.1f}% more expensive than the weighted cheapest.")
    else:
        print("verdict: config has no explicit price sort; cannot verify offline (use --probe).")

    update = result["config_update"]
    if update:
        state = "updated" if update["changed"] else "unchanged"
        print(f"order {state}: {', '.join(safe_text(tag) for tag in update['order'])}")


def model_json(result: dict, args) -> dict:
    def brief(row):
        return None if row is None else {
            k: row[k] for k in ("provider", "tag", "tier", "quant", "uptime", "weighted", "list_price")
        }

    return {
        "configured": {
            "model": result["model_id"],
            "provider": result["provider_id"],
            "variant": result["variant"],
            "service_tier": result["service_tier"],
            "provider_options": result["options"].get("provider") or {},
        },
        "ratio": result["ratio"],
        "ratio_source": {
            "model": result["ratio_source"],
            "messages": result["count"],
            "db": None if args.no_db else str(args.db),
        },
        "constraints": {
            "max_completion_tokens": result["max_output"],
            "min_uptime": args.min_uptime,
        },
        "cheapest": brief(result["best"]),
        "cheapest_no_flex": brief(result["best_no_flex"]),
        "config_pick": brief(result["pick"]),
        "match": result["verdict"],
        "config_update": result["config_update"],
        "endpoints": [
            {
                "rank": i + 1,
                "provider": r["provider"],
                "tag": r["tag"],
                "tier": r["tier"],
                "quant": r["quant"],
                "uptime": r["uptime"],
                "context": r["context"],
                "prices_per_million": {
                    "input": r["price"]["input"] * 1e6,
                    "cache_read": r["price"]["cache_read"] * 1e6,
                    "cache_write": r["price"]["cache_write"] * 1e6,
                    "output": r["price"]["output"] * 1e6,
                },
                "weighted_per_million": r["weighted"],
            }
            for i, r in enumerate(result["rows"])
        ],
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        prog="cheapest-provider",
        description="Find the cheapest OpenRouter provider, weighted by real token usage.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "examples:\n"
            "  cheapest-provider.py\n"
            "  cheapest-provider.py --add https://openrouter.ai/<author>/<model>\n"
            "  cheapest-provider.py --list\n"
            "  cheapest-provider.py --chart all --top 10\n"
            "  cheapest-provider.py --set-ratio 0.0393:0.9547:0.006\n"
            "  cheapest-provider.py --ratio 0.05:0.90:0.05\n"
            "  cheapest-provider.py --probe 3\n"
            "  cheapest-provider.py --emit-order\n"
        ),
    )
    ap.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    ap.add_argument("--config", default=str(DEFAULT_CONFIG), help="opencode.jsonc path")
    ap.add_argument("--provider", default="openrouter", help="provider id in config (default: openrouter)")
    ap.add_argument("--model", action="append", metavar="SLUG",
                    help="model slug to check; repeatable (default: every model in the config)")
    ap.add_argument("--all", action="store_true", help="check every model in the config (default)")
    ap.add_argument("--ratio", type=parse_ratio,
                    help="IN:CACHE_READ:OUT or IN:CACHE_READ:CACHE_WRITE:OUT (fractions or percent)")
    ap.add_argument("--set-ratio", metavar="MIX",
                    help="save a persistent token-mix override for this machine (same format as --ratio)")
    ap.add_argument("--clear-ratio", action="store_true",
                    help="remove the saved token-mix override")
    ap.add_argument("--ratio-per-model", action="store_true",
                    help="read the token mix per model instead of one shared mix for the comparison")
    ap.add_argument("--no-db", action="store_true", help="do not read token history from opencode.db")
    ap.add_argument("--db", default=str(DEFAULT_DB), help="opencode.db path")
    ap.add_argument("--min-uptime", type=float, default=90.0,
                    help="exclude endpoints below this 1-day uptime %% (default: 90; 0 disables)")
    ap.add_argument("--min-context", type=int, default=0, help="exclude endpoints with smaller context")
    ap.add_argument("--max-output", type=int, default=None,
                    help="required max_completion_tokens (default: auto from OpenCode models cache, capped at 256000)")
    ap.add_argument("--models-file", default=str(DEFAULT_MODELS),
                    help="OpenCode models.json cache used for the output limit")
    ap.add_argument("--require", default="tools,tool_choice",
                    help="comma-separated supported_parameters that must exist (default: tools,tool_choice)")
    ap.add_argument("--quantizations", default="",
                    help="comma-separated allowed quantizations, e.g. fp8 or fp8,mxfp4 (default: any)")
    ap.add_argument("--no-flex", action="store_true", help="exclude flex tier endpoints")
    ap.add_argument("--allow-priority", action="store_true", help="include priority tier endpoints (more expensive)")
    ap.add_argument("--top", type=int, default=12, help="rows to print (default: 12)")
    ap.add_argument("--endpoints-file", help="use a saved endpoints JSON instead of the API")
    ap.add_argument("--at", help="evaluate time-based overrides at this UTC time (ISO-8601)")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    ap.add_argument("--probe", nargs="?", const="1", default=None, metavar="N",
                    help="send N tiny live requests and report the provider actually chosen")
    ap.add_argument("--probe-model", help="model id to probe (default: configured model, incl. variant)")
    ap.add_argument("--tolerance", type=float, default=10.0,
                    help="probe tolerance in %% over the cheapest (default: 10)")
    ap.add_argument("--auth", default=str(DEFAULT_AUTH), help="auth.json path for --probe")
    ap.add_argument("--emit-order", action="store_true", help="print a provider.order array")
    ap.add_argument("--update-config", action="store_true",
                    help='rewrite each model\'s "order" array with the current cheapest list')
    ap.add_argument("--set-model", metavar="REF",
                    help="set the top-level default model (provider/model) and exit")
    manage = ap.add_mutually_exclusive_group()
    manage.add_argument("--add", metavar="URL", help="add a model by OpenRouter URL or slug, fill its order and compare")
    manage.add_argument("--remove", metavar="URL", help="remove a model by OpenRouter URL or slug, then compare the rest")
    ap.add_argument("--list", action="store_true", help="print configured models with their cheapest endpoint and price")
    ap.add_argument("--list-refs", action="store_true",
                    help="print configured models as 'provider/model<TAB>short-label' and exit")
    ap.add_argument("--order-limit", type=int, default=5, help="endpoints in --emit-order (default: 5)")
    ap.add_argument("--chart", default="auto", metavar="KIND",
                    help="none, auto, weighted, stack, compare, all (default: auto)")
    ap.add_argument("--bar-width", type=int, default=0, help="chart bar width (default: auto)")
    ap.add_argument("--ascii", action="store_true", help="ASCII bars instead of Unicode blocks")
    ap.add_argument("--no-color", action="store_true", help="disable ANSI colours")
    ap.add_argument("--cache-ttl", type=int, default=600,
                    help="seconds to reuse cached endpoint data (default: 600; 0 disables)")
    ap.add_argument("--cache-dir", default=str(CACHE_DIR / "cheapest"),
                    help="endpoint cache directory")
    ap.add_argument("--offline", action="store_true", help="use cached endpoint data only")
    args = ap.parse_args(argv)

    try:
        cfg_path = Path(args.config).expanduser()
        if args.set_ratio is not None:
            path = ratio_config_path(cfg_path)
            save_ratio_override(path, args.set_ratio)
            print(f"saved ratio override: {args.set_ratio.strip()} ({path})")
            return 0
        if args.clear_ratio:
            path = ratio_config_path(cfg_path)
            if path.exists():
                path.unlink()
                print(f"cleared ratio override ({path})")
            else:
                print(f"no saved ratio override ({path})")
            return 0

        if not cfg_path.exists():
            if args.add:
                cfg_path.parent.mkdir(parents=True, exist_ok=True)
                _write_atomic(
                    cfg_path,
                    '{\n  "$schema": "https://opencode.ai/config.json"\n}\n',
                    mode=0o600,
                )
            elif args.list_refs:
                return 0
            else:
                raise RuntimeError(f"config not found: {cfg_path}")
        cfg = load_jsonc(cfg_path)
        cache_dir = Path(args.cache_dir).expanduser()
        if args.list_refs:
            for provider_id, model_id, _ in resolve_models(cfg, args.model, args.provider):
                print(f"{provider_id}/{model_id}\t{descriptor(model_id)}")
            return 0
        if args.set_model:
            changed = set_default_model(cfg_path, args.set_model)
            print(f"model default {'updated' if changed else 'unchanged'}: {args.set_model}")
            return 0
        if args.add or args.remove:
            value = args.add or args.remove
            slug = parse_model_slug(value, args.provider)
            configured = ((provider_table(cfg).get(args.provider) or {}).get("models") or {})
            if args.remove:
                if slug not in configured:
                    raise RuntimeError(f"model {slug!r} is not configured under {args.provider!r}")
                default = cfg.get("model")
                if isinstance(default, str) and (
                    default == f"{args.provider}/{slug}" or default.endswith("/" + slug)
                ):
                    raise RuntimeError(
                        f'the top-level "model" default points at {slug}; change it first (--set-model)'
                    )
                if not remove_model_from_config(cfg_path, args.provider, slug):
                    raise RuntimeError(f"model {slug!r} not found in {cfg_path}")
                remove_endpoint_cache(cache_dir, slug)
                print(f"removed model: {args.provider}/{slug}")
                cfg = load_jsonc(cfg_path)
                remaining = ((provider_table(cfg).get(args.provider) or {}).get("models") or {})
                if not remaining:
                    print("no models configured; add one with --add <openrouter-url> or press [a] in the opencode menu")
                    return 0
            else:
                try:
                    probe_endpoints = fetch_endpoints(
                        slug, args.endpoints_file, cache_dir, args.cache_ttl, args.offline
                    )
                except RuntimeError as exc:
                    raise RuntimeError(f"OpenRouter model {slug!r} is not available: {exc}")
                if not probe_endpoints:
                    raise RuntimeError(f"OpenRouter model {slug!r} has no endpoints")
                if slug in configured:
                    print(f"already configured: {args.provider}/{slug}")
                else:
                    contexts = [int(ep.get("context_length") or 0) for ep in probe_endpoints]
                    outputs = [
                        int(ep.get("max_completion_tokens") or 0) for ep in probe_endpoints
                        if isinstance(ep.get("max_completion_tokens"), (int, float))
                    ]
                    limit = None
                    if contexts and max(contexts) > 0:
                        limit = {"context": max(contexts)}
                        if outputs and max(outputs) > 0:
                            limit["output"] = max(outputs)
                    if add_model_to_config(cfg_path, args.provider, slug,
                                           display_name_for(slug), limit):
                        print(f"added model: {args.provider}/{slug}")
                        cfg = load_jsonc(cfg_path)
                args.update_config = True
        specs = resolve_models(cfg, args.model, args.provider)

        now = datetime.now(timezone.utc)
        if args.at:
            raw = args.at.replace("Z", "+00:00")
            now = datetime.fromisoformat(raw)
            if now.tzinfo is None:
                now = now.replace(tzinfo=timezone.utc)
            now = now.astimezone(timezone.utc)

        db_path = Path(args.db).expanduser()
        shared_ratio: dict = {}
        shared_count = 0
        shared_source = ""
        ratio_is_override = False
        if args.ratio:
            shared_ratio, shared_source = args.ratio, "cli --ratio"
            ratio_is_override = True
        else:
            env_ratio = os.environ.get("OPENCODE_CHEAPEST_RATIO", "").strip()
            if env_ratio:
                try:
                    shared_ratio = _coerce_ratio(env_ratio)
                except (argparse.ArgumentTypeError, ValueError) as exc:
                    raise RuntimeError(f"invalid OPENCODE_CHEAPEST_RATIO: {exc}")
                shared_source = "env OPENCODE_CHEAPEST_RATIO"
                ratio_is_override = True
            else:
                saved = load_ratio_override(ratio_config_path(cfg_path))
                if saved:
                    shared_ratio, shared_source = saved, "saved override"
                    ratio_is_override = True
                elif not args.no_db:
                    for provider_id, model_id, _ in specs:
                        ratio, count, source = lookup_ratio(db_path, provider_id, model_id)
                        if ratio:
                            shared_ratio, shared_count, shared_source = ratio, count, source
                            break
        if not shared_ratio:
            shared_ratio, shared_source = dict(DEFAULT_RATIO), "fallback defaults"
            print(
                "warning: no token history for these models; using realistic defaults "
                f"({fmt_pct(shared_ratio['input'])} input / {fmt_pct(shared_ratio['cache_read'])} cache / "
                f"{fmt_pct(shared_ratio['output'])} output). Pin a mix with: "
                "--set-ratio IN:CACHE_READ[:CACHE_WRITE]:OUT",
                file=sys.stderr,
            )

        required = [p.strip() for p in (args.require or "").split(",") if p.strip()]
        include_flex = not args.no_flex
        allowed_quants = {
            q.strip().lower() for q in (args.quantizations or "").split(",") if q.strip()
        } or None
        min_uptime = args.min_uptime if args.min_uptime > 0 else None

        results: list[dict] = []
        for provider_id, model_id, options in specs:
            base_model, variant = split_variant(model_id)
            ratio, count, source = shared_ratio, shared_count, shared_source
            if args.ratio_per_model and not args.no_db and not ratio_is_override:
                own, own_count, own_source = lookup_ratio(db_path, provider_id, model_id)
                if own:
                    ratio, count, source = own, own_count, own_source

            endpoints = fetch_endpoints(
                base_model, args.endpoints_file, cache_dir, args.cache_ttl, args.offline
            )
            max_output = args.max_output
            if max_output is None:
                declared = model_output_limit(Path(args.models_file).expanduser(), provider_id, model_id)
                max_output = min(declared, OPENCODE_MAX_OUTPUT) if declared else OPENCODE_MAX_OUTPUT

            rows, skipped = analyze(
                endpoints, now, ratio, min_uptime, args.min_context, max_output,
                required, include_flex, args.allow_priority, allowed_quants,
            )
            if not rows:
                raise RuntimeError(
                    f"{model_id}: no endpoints left after filtering; "
                    "try --min-uptime 0 or --require ''"
                )
            rows_all = rows
            if min_uptime is not None:
                rows_all, _ = analyze(
                    endpoints, now, ratio, None, args.min_context, max_output,
                    required, include_flex, args.allow_priority, allowed_quants,
                )

            best = rows[0]
            best_no_flex = next((r for r in rows if r["tier"] != TIER_FLEX), None)
            service_tier = (options.get("serviceTier") or options.get("service_tier") or "").lower()
            pick = config_pick(rows_all, variant, options)
            results.append({
                "provider_id": provider_id,
                "model_id": model_id,
                "base": base_model,
                "variant": variant,
                "options": options,
                "service_tier": service_tier or None,
                "ratio": ratio,
                "count": count,
                "ratio_source": source,
                "max_output": max_output,
                "rows": rows,
                "rows_all": rows_all,
                "skipped": skipped,
                "best": best,
                "best_no_flex": best_no_flex,
                "pick": pick,
                "verdict": compute_verdict(pick, best, min_uptime),
                "new_order": [r["tag"] for r in rows[: max(1, args.order_limit)] if r.get("tag")],
                "config_update": None,
            })

        if args.update_config:
            changed = update_order_in_config(
                cfg_path,
                [(r["provider_id"], r["model_id"], r["new_order"]) for r in results],
            )
            for r in results:
                r["config_update"] = {
                    "changed": bool(changed.get(r["model_id"])),
                    "order": r["new_order"],
                }
                if r["config_update"]["changed"]:
                    provider_opts = dict(r["options"].get("provider") or {})
                    provider_opts["order"] = r["new_order"]
                    r["options"] = {**r["options"], "provider": provider_opts}
                    r["pick"] = config_pick(r["rows_all"], r["variant"], r["options"])
                    r["verdict"] = compute_verdict(r["pick"], r["best"], min_uptime)

        if args.list:
            if args.json:
                print(json.dumps({"models": [
                    {
                        "model": r["model_id"],
                        "ref": f"{r['provider_id']}/{r['model_id']}",
                        "descriptor": descriptor(r["model_id"]),
                        "cheapest": r["best"]["tag"],
                        "provider": r["best"]["provider"],
                        "weighted_per_million": r["best"]["weighted"],
                    }
                    for r in results
                ]}, indent=2))
            else:
                print("configured models:")
                labels = [safe_text(descriptor(r["model_id"])) for r in results]
                pad = max((len(label) for label in labels), default=4)
                for label, r in zip(labels, results):
                    b = r["best"]
                    print(
                        f"  {label:<{pad}}  "
                        f"{safe_text(r['provider_id'])}/{safe_text(r['model_id']):<48} "
                        f"{safe_text(b['provider'])} [{safe_text(b['tag'])}]  ${b['weighted']:.5f}/M"
                    )
            return 0

        probe_result = None
        probe_ok = None
        if args.probe is not None:
            if len(results) != 1:
                raise RuntimeError("--probe supports one model; pass a single --model")
            result = results[0]
            try:
                probe_count = int(args.probe)
            except ValueError:
                raise RuntimeError("--probe expects a number")
            key = None
            auth_path = Path(args.auth).expanduser()
            if auth_path.exists():
                auth = json.loads(auth_path.read_text(encoding="utf-8"))
                entry = auth.get("openrouter") or {}
                key = entry.get("key") or entry.get("access")
            if not key:
                raise RuntimeError(f"no OpenRouter key found in {auth_path}")

            if args.probe_model:
                probe_model, probe_variant = split_variant(args.probe_model)
            else:
                probe_model, probe_variant = result["base"], result["variant"]
            probe_provider_opts = dict(result["options"].get("provider") or {})
            body = {
                "model": probe_model + (f":{probe_variant}" if probe_variant else ""),
                "messages": [{"role": "user", "content": "Reply with one word: OK"}],
                "stream": False,
            }
            if result["max_output"]:
                body["max_completion_tokens"] = result["max_output"]
            else:
                body["max_tokens"] = 1
            if probe_provider_opts:
                body["provider"] = probe_provider_opts
            if result["service_tier"]:
                body["service_tier"] = result["service_tier"]
            if required:
                body["tools"] = [{
                    "type": "function",
                    "function": {
                        "name": "noop",
                        "description": "no-op",
                        "parameters": {"type": "object", "properties": {}},
                    },
                }]
                body["tool_choice"] = "auto"

            attempts = []
            for _ in range(max(1, probe_count)):
                resp = http_json(f"{API_BASE}/chat/completions", body, key)
                if resp.get("error"):
                    attempts.append({"error": resp["error"]})
                    continue
                attempts.append({
                    "provider": resp.get("provider"),
                    "service_tier": resp.get("service_tier"),
                    "id": resp.get("id"),
                    "usage": resp.get("usage"),
                })
            probe_result = {"model": body["model"], "attempts": attempts}

            expected = result["best"]
            actual_ep = None
            last = next((a for a in reversed(attempts) if a.get("provider")), None)
            if last:
                candidates = [
                    r for r in result["rows"]
                    if (r["provider"] or "").lower() == (last["provider"] or "").lower()
                    and ((last.get("service_tier") or "default").lower() in (r["tier"], "default"))
                ]
                if not candidates:
                    candidates = [
                        r for r in result["rows"]
                        if (r["provider"] or "").lower() == (last["provider"] or "").lower()
                    ]
                actual_ep = min(candidates, key=lambda r: r["weighted"]) if candidates else None
                if actual_ep:
                    probe_ok = actual_ep["weighted"] <= expected["weighted"] * (1 + args.tolerance / 100)
                else:
                    probe_ok = False

        multi = len(results) > 1
        charts = chosen_charts(args, multi)
        interactive = sys.stdout.isatty()
        color = interactive and not args.no_color and not os.environ.get("NO_COLOR")
        ascii_mode = args.ascii or not interactive
        width = bar_width(args)
        top = max(1, args.top)

        if args.json:
            if multi:
                payload = {
                    "ratio": shared_ratio,
                    "ratio_source": {
                        "model": shared_source,
                        "messages": shared_count,
                        "db": None if args.no_db else str(args.db),
                    },
                    "constraints": {
                        "min_uptime": args.min_uptime,
                        "required_parameters": required,
                    },
                    "comparison": comparison_json(results),
                    "models": [model_json(r, args) for r in results],
                }
            else:
                payload = model_json(results[0], args)
            if probe_result:
                payload["probe"] = probe_result
                payload["probe_ok"] = probe_ok
            print(json.dumps(payload, indent=2))
        else:
            if multi:
                detailed = bool({"compare", "weighted", "stack"} & charts) or not charts
                labels = ", ".join(safe_text(descriptor(r["model_id"])) for r in results)
                source = safe_text(shared_source)
                if shared_count:
                    source += f", {shared_count} messages"
                if "duel" in charts and not detailed:
                    short = safe_text(shared_source)
                    if shared_count:
                        origin = safe_text(descriptor(short)) if short in {r["model_id"] for r in results} else short
                        short = f"{shared_count} msgs on {origin}"
                    else:
                        parts = [
                            f"in {fmt_pct(shared_ratio['input'])}",
                            f"cache {fmt_pct(shared_ratio['cache_read'])}",
                        ]
                        if shared_ratio["cache_write"] > 1e-9:
                            parts.append(f"cache write {fmt_pct(shared_ratio['cache_write'])}")
                        parts.append(f"out {fmt_pct(shared_ratio['output'])}")
                        short = f"{shared_source} ({' / '.join(parts)})"
                    print(f"comparing {labels}  |  ratio: {short}  |  weighted $/M of the cheapest endpoint")
                    print()
                else:
                    print("models: " + ", ".join(
                        f"{safe_text(r['provider_id'])}/{safe_text(r['model_id'])}" for r in results
                    ))
                    print(
                        f"ratio ({source}): input {fmt_pct(shared_ratio['input'])} | "
                        f"cache read {fmt_pct(shared_ratio['cache_read'])} | "
                        f"cache write {fmt_pct(shared_ratio['cache_write'])} | "
                        f"output {fmt_pct(shared_ratio['output'])}"
                    )
                    limits = sorted({r["max_output"] for r in results})
                    limit_text = f"{limits[0]:,}" if len(limits) == 1 else ", ".join(
                        f"{safe_text(descriptor(r['model_id']))} >= {r['max_output']:,}" for r in results
                    )
                    print(
                        f"filters: uptime >= {args.min_uptime:g}% | max_completion_tokens: "
                        f"{limit_text} | {', '.join(safe_text(p) for p in required) or 'no required params'}"
                    )
                    print()
                if "duel" in charts:
                    chart_duel(results, width, color, ascii_mode)
                    for r in results:
                        if r["verdict"] is False:
                            print()
                            print(f"{safe_text(descriptor(r['model_id']))}  "
                                  f"{safe_text(r['provider_id'])}/{safe_text(r['model_id'])}")
                            print_result_lines(r, args)
                if detailed:
                    if "duel" in charts:
                        print()
                    if "compare" in charts:
                        render_comparison(results, color)
                    for r in results:
                        print()
                        print(f"{safe_text(descriptor(r['model_id']))}  "
                              f"{safe_text(r['provider_id'])}/{safe_text(r['model_id'])}")
                        if "weighted" in charts:
                            chart_weighted(r, top, width, color, ascii_mode)
                        if "stack" in charts:
                            chart_stack(r, top, width, color, ascii_mode)
                        if "weighted" in charts or "stack" in charts:
                            print()
                        if r["skipped"]:
                            print("filtered: " + ", ".join(f"{k}={v}" for k, v in r["skipped"].items() if v))
                        print_result_lines(r, args)
                        if probe_result and r is results[0]:
                            print()
                            print(f"probe: {safe_text(probe_result['model'])} x{len(probe_result['attempts'])}")
                            for a in probe_result["attempts"]:
                                if a.get("error"):
                                    print(f"  error: {safe_text(a['error'])}")
                                else:
                                    print(f"  served by: {safe_text(a.get('provider'))} "
                                          f"(tier={safe_text(a.get('service_tier') or 'default')})")
                            if probe_ok is True:
                                print("probe verdict: OK - actual provider is within tolerance of the weighted cheapest.")
                            elif probe_ok is False:
                                print("probe verdict: MISMATCH - actual provider is not the weighted cheapest.")
                            else:
                                print("probe verdict: could not determine (no provider in response).")
            else:
                r = results[0]
                print(f"model: {safe_text(r['provider_id'])}/{safe_text(r['model_id'])}")
                provider_options = r["options"].get("provider") or {}
                if provider_options:
                    print(f"config provider options: {json.dumps(provider_options)}")
                if r["service_tier"]:
                    print(f"config service tier: {safe_text(r['service_tier'])}")
                print()
                print_table(r["rows"], r["best"], r["pick"], top, r["skipped"], r["ratio"], r["count"], args,
                            source=r["ratio_source"])
                print()
                print_result_lines(r, args)
                if probe_result:
                    print()
                    print(f"probe: {safe_text(probe_result['model'])} x{len(probe_result['attempts'])}")
                    for a in probe_result["attempts"]:
                        if a.get("error"):
                            print(f"  error: {safe_text(a['error'])}")
                        else:
                            print(f"  served by: {safe_text(a.get('provider'))} "
                                  f"(tier={safe_text(a.get('service_tier') or 'default')})")
                    if probe_ok is True:
                        print("probe verdict: OK - actual provider is within tolerance of the weighted cheapest.")
                    elif probe_ok is False:
                        print("probe verdict: MISMATCH - actual provider is not the weighted cheapest.")
                    else:
                        print("probe verdict: could not determine (no provider in response).")
                if charts:
                    print()
                    for r in results:
                        if "weighted" in charts:
                            chart_weighted(r, top, width, color, ascii_mode)
                        if "stack" in charts:
                            chart_stack(r, top, width, color, ascii_mode)

        if args.emit_order:
            print()
            if multi:
                for r in results:
                    order = [row["tag"] for row in r["rows"][: max(1, args.order_limit)] if row.get("tag")]
                    print(f'{r["model_id"]}: "order": ' + json.dumps(order))
            else:
                order = [row["tag"] for row in results[0]["rows"][: max(1, args.order_limit)] if row.get("tag")]
                print('"order": ' + json.dumps(order))

        if probe_ok is False:
            return 1
        if any(r["verdict"] is False for r in results):
            return 1
        return 0

    except (RuntimeError, OSError, json.JSONDecodeError) as exc:
        print(f"error: {safe_text(exc)}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
