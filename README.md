# opencode-cheapest-provider

Find the cheapest OpenRouter upstream provider for the model you use in
[OpenCode](https://opencode.ai), weighted by the token mix your own sessions
actually produce — not just the list price.

For coding agents, most tokens are cache reads, so the provider with the
cheapest nominal input price is often not the cheapest in practice. This tool
pulls live endpoint prices and uptime from OpenRouter, weights them by your
real input / cache-read / cache-write / output shares from the local OpenCode
database, and writes a cheapest-first `provider.order` array into your
`opencode.jsonc`.

```
comparing 1017, 1214  |  ratio: 244 msgs on 1017  |  weighted $/M of the cheapest endpoint

cheapest cost, weighted $/M (lower is better)
  1017  ############################################  0.00551  Tenstorrent [tenstorrent/fp8]
  1214  ######################                        0.00445  Anyscale [anyscale]    -19.2%

  1214 is 19.2% cheaper than 1017 at your token mix.
```

Not affiliated with OpenCode or OpenRouter.

## Features

- Weighted cost using your real token mix (read read-only from `opencode.db`),
  with a sane fallback when there is no history yet.
- Filters endpoints by 1-day uptime, required parameters (`tools`,
  `tool_choice`), context/output limits and tier policy.
- Compares several models side by side (for example two snapshots of the same
  model) and shows how much cheaper one is than the other.
- Adds and removes models by OpenRouter URL or `author/model` slug.
- Writes the `order` array into `opencode.jsonc` **while preserving comments
  and formatting**, for both the current V2 config shape and the deprecated V1
  shape.
- A thin `opencode` wrapper refreshes the orders, shows the comparison, offers
  a per-session model pick, and restores the config when OpenCode exits.
- Terminal charts (head-to-head by default, detailed on demand) with ASCII and
  `NO_COLOR` fallbacks.
- Pure Python 3.10+ standard library, single file, no dependencies.

## Requirements

- Python >= 3.10. On macOS the system `python3` is often older: run
  `brew install python@3.12` (or install from python.org). `install.sh` picks
  the first suitable interpreter it finds, or use
  `OPENCODE_CHEAPEST_PYTHON=/path/to/python3.12 ./install.sh`.
- Bash (Linux, or macOS's built-in bash 3.2)
- [OpenCode](https://opencode.ai) with an OpenRouter account/key
- Network access to `https://openrouter.ai/api/v1` (prices are cached for 10
  minutes in `~/.cache/opencode/cheapest/`)

## Install

```bash
git clone https://github.com/followthebits/opencode-cheapest-provider.git
cd opencode-cheapest-provider
./install.sh
```

`install.sh` installs:

| What | Where |
| --- | --- |
| checker | `~/.config/opencode/bin/cheapest-provider.py` |
| command | `~/.local/bin/cheapest-provider` (shim using the detected Python) |
| verify script | `~/.config/opencode/bin/verify-cheapest-provider.sh` |
| wrapper | `~/.local/bin/opencode` |
| PATH guard | your shell rc (`~/.zshrc` / `~/.bashrc` / `~/.bash_profile`; created if missing) |

No models are configured by default. Add one now:

```bash
cheapest-provider --add https://openrouter.ai/<author>/<model>
```

Or pass models directly to the installer:

```bash
./install.sh https://openrouter.ai/deepseek/deepseek-v4.1-flash-1214 \
             https://openrouter.ai/deepseek/deepseek-v4.1-flash-1017
```

If `opencode.jsonc` does not exist yet, a minimal one is created. An existing
config is only changed when you explicitly add, remove or update a model;
those edits keep a timestamped `opencode.jsonc.bak.*` copy next to the file.

Open a new terminal (or reload your shell rc: `source ~/.zshrc` on zsh,
`source ~/.bashrc` on bash) so `~/.local/bin` is first in `PATH`, then run:

```bash
opencode
```

### Update

```bash
cd opencode-cheapest-provider
git pull
./install.sh
```

### Uninstall

```bash
./uninstall.sh
```

This removes the checker, the `cheapest-provider` command, the verify script,
the wrapper and the PATH block. Model entries in `opencode.jsonc` are left
alone; remove them with `cheapest-provider --remove <url-or-slug>`.

## Usage

### Wrapper menu

On a plain `opencode` launch (no arguments, or just a directory) the wrapper
runs the check, updates each model's order and prints the comparison. In a
terminal it then shows a menu built from your configured models:

```
model for this session: [1] 1017   [2] 1214   [a] add   [r] remove   [c] charts   [Enter] keep current
>
```

| Choice | Action |
| --- | --- |
| number | use that model as the default **for this launch only**; the config is restored when OpenCode exits |
| `a` | add a model from an OpenRouter URL or `author/model` slug, fill its order and compare |
| `r` | remove a model by number, URL or slug |
| `c` | print the detailed charts and tables for every model |
| Enter | start OpenCode without changing the default model |

The chosen model is never persisted, so nothing is remembered between
launches. Other commands (`opencode run ...`, `opencode upgrade`, ...) pass
straight through without running the check. On macOS the wrapper finds
OpenCode in `~/.opencode/bin`, `/opt/homebrew/bin` (Apple Silicon Homebrew),
`/usr/local/bin` and `/usr/bin`; set `OPENCODE_REAL_BIN` to point at a
different binary.

Bypass the wrapper check for one launch:

```bash
OPENCODE_SKIP_CHEAPEST_CHECK=1 opencode
```

### Adding and removing models

```bash
cheapest-provider --add https://openrouter.ai/deepseek/deepseek-v4.1-flash-1214
cheapest-provider --add https://openrouter.ai/deepseek/deepseek-v4.1-flash-1214/providers?sort=price
cheapest-provider --add https://openrouter.ai/api/v1/models/deepseek/deepseek-v4.1-flash-1214/endpoints
cheapest-provider --add deepseek/deepseek-v4.1-flash-1214

cheapest-provider --remove https://openrouter.ai/deepseek/deepseek-v4.1-flash-1017
cheapest-provider --list        # configured models with cheapest endpoint and price
```

- The slug is extracted from any `openrouter.ai` URL (with or without
  `https://`) or accepted bare as `author/model`.
- The model is validated against OpenRouter before anything is written; an
  unknown model leaves the config untouched.
- Adding fills the model entry with a display name, `limit` (context/output
  from the API) and a fresh cheapest `order`, then runs the comparison.
- Removing accepts a number (in the menu), URL or slug. It refuses only when
  the top-level `"model"` default points at that model; removing the last
  model is allowed and leaves the menu offering `[a] add model`.

### Checker CLI

```bash
cheapest-provider                       # every model in the config
cheapest-provider --model deepseek/deepseek-v4.1-flash-1214
cheapest-provider --chart all --top 12  # duel + table + per-endpoint + composition
cheapest-provider --chart weighted      # per-endpoint bars only
cheapest-provider --chart stack         # input / cache / output cost split
cheapest-provider --chart compare       # comparison table only
cheapest-provider --chart none          # tables and verdicts, no charts
cheapest-provider --update-config       # refresh every model's order array
cheapest-provider --set-model openrouter/deepseek/deepseek-v4.1-flash-1214
cheapest-provider --emit-order          # print the order array without editing
cheapest-provider --json                # machine-readable output
cheapest-provider --probe 3             # send tiny requests; report provider actually used
cheapest-provider --ratio 0.0393:0.9547:0.0060   # one-off token mix override
cheapest-provider --set-ratio 0.0393:0.9547:0.0060  # save override for this machine
cheapest-provider --clear-ratio         # remove the saved override
cheapest-provider --ratio-per-model     # use each model's own history (when no override)
cheapest-provider --offline             # cached endpoint data only
cheapest-provider --list-refs           # provider/model<TAB>short-label (menu helper)
cheapest-provider --version
```

Useful flags: `--top N`, `--min-uptime PCT` (default 90, 0 disables),
`--min-context N`, `--max-output N`, `--require a,b`, `--quantizations
fp8,mxfp4`, `--no-flex`, `--allow-priority`, `--no-db`, `--db PATH`,
`--at ISO-TIME`, `--ascii`, `--no-color`, `--bar-width N`, `--cache-ttl SEC`,
`--cache-dir DIR`, `--endpoints-file FILE`.

Exit codes: `0` match, `1` mismatch / probe mismatch, `2` error.

### Verify installation

```bash
~/.config/opencode/bin/verify-cheapest-provider.sh
```

Read-only: checks that the config parses, every model has an `order` array,
and each model's order matches its weighted cheapest.

## How it works

1. Reads your `opencode.jsonc` for configured models and routing options.
2. Fetches `https://openrouter.ai/api/v1/models/<slug>/endpoints` (cached 10
   minutes in `~/.cache/opencode/cheapest/`).
3. Computes the token mix from assistant messages in
   `~/.local/share/opencode/opencode.db` (opened read-only). Both OpenCode
   storage schemas are read: the legacy `message` table (`data.role`,
   `data.providerID`, `data.modelID`) and the V2 `session_message` table
   (`type='assistant'`, `data.model.providerID`, `data.model.id`), whichever
   exist; token counts are summed across both. A model with no
   history inherits the mix of its family (e.g. a new snapshot reuses the
   previous snapshot's mix). There is deliberately **no provider-wide
   fallback** to unrelated models: if there is no exact or family history the
   built-in realistic defaults are used (3.93% input / 95.47% cache read /
   0.60% output) and a warning is printed. By default one shared mix is used
   for the whole comparison so models are compared on the same workload;
   `--ratio-per-model` uses each model's own history when no override is set.
4. Filters endpoints: status ok, service tier (default + flex, optionally
   priority), quantization, 1-day uptime, minimum context, required parameters
   and `max_completion_tokens` (OpenCode's 256k output request by default).
5. Applies time-based price overrides if present, weights input / cache read /
   cache write / output prices by the token mix, and sorts cheapest first.
6. Checks which endpoint the current config would pick and reports whether it
   matches.
7. With `--update-config`, rewrites each model's `provider.order` array to the
   cheapest (stable, uptime-preferring) endpoints. Comments are preserved.

### Pinning the token mix

Different machines can have very different local histories, which changes the
weighted costs and sometimes which endpoint is cheapest. To compare on the
same workload everywhere, save an override once per machine:

```bash
cheapest-provider --set-ratio 0.0393:0.9547:0:0.0060   # 3.93% input, 95.47% cache read, 0.60% output
```

Values are fractions or percentages, in the form
`IN:CACHE_READ:OUT` or `IN:CACHE_READ:CACHE_WRITE:OUT`. The override is stored
in `cheapest-provider.json` next to `opencode.jsonc` and is picked up
automatically by the checker, the `opencode` wrapper and the menu.

Precedence: `--ratio` (one run) → `OPENCODE_CHEAPEST_RATIO` env →
saved override → exact model history → family history → built-in realistic
defaults (with a warning). `OPENCODE_CHEAPEST_RATIO_FILE` points the override
at a different file; `--clear-ratio` removes it.

### Configuration shape

Current V2 `opencode.jsonc`:

```jsonc
{
  "providers": {
    "openrouter": {
      "models": {
        "deepseek/deepseek-v4.1-flash-1214": {
          "name": "DeepSeek-V4.1-Flash-1214",
          "limit": { "context": 1048576, "output": 943718 },
          "body": {
            "provider": {
              // Cheapest first, weighted by real input/cache/output usage.
              "order": ["anyscale", "together/spot"],
              "allow_fallbacks": true,
              "require_parameters": true
            }
          }
        }
      }
    }
  }
}
```

The deprecated V1 shape (`provider.<id>.models.<model>.options.provider`) is
also understood.

## Privacy and security

- No telemetry, no analytics, no third-party requests other than
  `openrouter.ai/api/v1`.
- `opencode.db` is opened read-only (`mode=ro`); only token counts and model
  IDs of assistant messages are read (from `message` and/or `session_message`).
- The OpenRouter API key from `~/.local/share/opencode/auth.json` is read only
  when you pass `--probe`, kept in memory for that request, and never printed
  or stored.
- Endpoint prices are cached unauthenticated in
  `~/.cache/opencode/cheapest/`.
- Config edits use secure temporary files (`0600` before content is written)
  and atomic `os.replace`, and keep a timestamped backup. New configs are
  created with mode `0600`; keep existing configs at `0600` if they contain
  provider keys or custom headers.
- The wrapper's per-session config snapshot is kept at `0600`. On exit it
  restores the config only if the file still matches the wrapper's own edit;
  if another window changed the config, it leaves the file alone and prints a
  warning. As with any shell trap, a hard kill (`SIGKILL`) or crash can leave
  the per-session model selection in place.
- Model URLs are restricted to `openrouter.ai` / `www.openrouter.ai` over
  HTTPS (or bare `author/model` slugs); malformed slugs and path traversal are
  rejected. OpenRouter API calls refuse HTTP redirects so the API key cannot
  be forwarded to another host.

## Limitations

- Prices, endpoints and uptime come from OpenRouter's public API and change
  often; the tool only shows the data at the time of the check.
- The default routing constraint assumes OpenCode requests up to 256,000
  output tokens. Use `--max-output` if your setup differs.
- The OpenRouter key lookup supports `~/.local/share/opencode/auth.json`; for
  other credential stores use `--auth PATH` or skip `--probe`.
- Linux and macOS are supported; CI runs the test suite and a sandboxed
  install/uninstall on both Linux and macOS (with macOS's system bash 3.2).
- Not every OpenRouter endpoint exposes cache pricing; missing cache prices
  are charged at the prompt price.

## Development

```bash
python3 -m unittest discover -s tests -v
```

The test suite uses saved endpoint fixtures, no network and no real OpenCode
data. GitHub Actions runs it on Python 3.10, 3.11 and 3.12.

## License

[MIT](LICENSE) © 2026 Markus Dröws (followthebits)
