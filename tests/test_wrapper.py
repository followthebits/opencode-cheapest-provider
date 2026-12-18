import os
import pty
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FIXTURE = ROOT / "tests" / "fixtures" / "endpoints.json"
SLUG = "deepseek/deepseek-v4.1-flash-1214"
REF = f"openrouter/{SLUG}"

WRAPPER_CONFIG = """{
  "$schema": "https://opencode.ai/config.json",
  "providers": {
    "openrouter": {
      "name": "OpenRouter",
      "models": {
        "deepseek/deepseek-v4.1-flash-1214": {
          "name": "DeepSeekv4.1-Flash-1214",
          "body": {
            "provider": {
              "order": [
                "cheap/fp8",
                "pricey/fp8",
                "flex/fp8",
                "nocache/fp8"
              ],
              "allow_fallbacks": true,
              "require_parameters": true
            }
          }
        }
      }
    }
  }
}
"""


def clean_env(home: Path, tmpdir: Path) -> dict:
    env = os.environ.copy()
    for key in (
        "OPENCODE_CONFIG",
        "OPENCODE_CHEAPEST_PROVIDER",
        "OPENCODE_CHEAPEST_PYTHON",
        "OPENCODE_REAL_BIN",
        "OPENCODE_CHEAPEST_WRAPPER",
        "OPENCODE_CHEAPEST_SHIM",
        "OPENCODE_CHEAPEST_RATIO",
        "OPENCODE_CHEAPEST_RATIO_FILE",
        "OPENCODE_SKIP_CHEAPEST_CHECK",
        "XDG_CONFIG_HOME",
        "XDG_CACHE_HOME",
        "XDG_DATA_HOME",
    ):
        env.pop(key, None)
    env.update({
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "XDG_DATA_HOME": str(home / ".local" / "share"),
        "TMPDIR": str(tmpdir),
        "NO_COLOR": "1",
        "SHELL": "/bin/bash",
    })
    return env


def write_executable(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)


def run_pty(argv, env: dict, data: bytes = b"1\n", timeout: int = 20):
    master, slave = pty.openpty()
    proc = subprocess.Popen(
        argv,
        stdin=slave,
        stdout=slave,
        stderr=slave,
        env=env,
        cwd=str(ROOT),
        close_fds=True,
    )
    os.close(slave)
    output = bytearray()

    def reader():
        while True:
            try:
                chunk = os.read(master, 4096)
            except OSError:
                break
            if not chunk:
                break
            output.extend(chunk)

    thread = threading.Thread(target=reader, daemon=True)
    thread.start()
    try:
        os.write(master, data)
    except OSError:
        pass
    try:
        rc = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        raise
    thread.join(timeout=2)
    os.close(master)
    return rc, output.decode(errors="replace")


class WrapperSecurityTests(unittest.TestCase):
    def make_sandbox(self, config_mode: int = 0o644):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        home = root / "home"
        home.mkdir()
        tmpdir = root / "tmp"
        tmpdir.mkdir()
        env = clean_env(home, tmpdir)

        subprocess.run(
            [str(ROOT / "install.sh")],
            cwd=str(ROOT),
            env=env,
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

        cfg = home / ".config" / "opencode" / "opencode.jsonc"
        cfg.write_text(WRAPPER_CONFIG, encoding="utf-8")
        cfg.chmod(config_mode)

        cache = home / ".cache" / "opencode" / "cheapest"
        cache.mkdir(parents=True, exist_ok=True)
        safe = SLUG.replace("/", "_")
        (cache / f"cheapest-endpoints-{safe}.json").write_text(
            FIXTURE.read_text(encoding="utf-8"), encoding="utf-8"
        )

        fake = home / ".opencode" / "bin" / "opencode"
        write_executable(
            fake,
            """#!/usr/bin/env bash
if [ "${1:-}" = "reload" ]; then
    exit 0
fi
if [ -n "${OBSERVE_FILE:-}" ]; then
    for f in "${TMPDIR:-/tmp}"/opencode-jsonc.*; do
        [ -f "$f" ] || continue
        stat -c '%a' "$f" > "$OBSERVE_FILE" 2>/dev/null || stat -f '%Lp' "$f" > "$OBSERVE_FILE"
        break
    done
fi
if [ -n "${MUTATE_CONFIG:-}" ]; then
    printf '\\n// concurrent edit\\n' >> "$MUTATE_CONFIG"
fi
exit 0
""",
        )
        return root, home, tmpdir, env, cfg

    def test_snapshot_is_private_and_restores(self):
        root, home, tmpdir, env, cfg = self.make_sandbox(config_mode=0o644)
        original = cfg.read_text(encoding="utf-8")
        observed = tmpdir / "snapshot-mode"
        env["OBSERVE_FILE"] = str(observed)

        rc, out = run_pty([str(home / ".local" / "bin" / "opencode")], env)

        self.assertEqual(rc, 0, out)
        self.assertTrue(observed.exists(), out)
        self.assertEqual(observed.read_text(encoding="utf-8").strip(), "600")
        self.assertEqual(cfg.read_text(encoding="utf-8"), original)
        self.assertNotIn('"model"', cfg.read_text(encoding="utf-8"))
        self.assertEqual(list(tmpdir.glob("opencode-jsonc.*")), [])

    def test_concurrent_edit_is_not_clobbered(self):
        root, home, tmpdir, env, cfg = self.make_sandbox(config_mode=0o600)
        env["MUTATE_CONFIG"] = str(cfg)

        rc, out = run_pty([str(home / ".local" / "bin" / "opencode")], env)

        self.assertEqual(rc, 0, out)
        text = cfg.read_text(encoding="utf-8")
        self.assertIn("// concurrent edit", text)
        self.assertIn(f'"model": "{REF}"', text)
        self.assertIn("changed in another window", out)
        self.assertEqual(list(tmpdir.glob("opencode-jsonc.*")), [])


class InstallerQuotingTests(unittest.TestCase):
    def test_metacharacter_home_paths_are_quoted(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home '$(touch pwned)' \"q\""
            home.mkdir()
            tmpdir = root / "tmp"
            tmpdir.mkdir()
            env = clean_env(home, tmpdir)

            result = subprocess.run(
                [str(ROOT / "install.sh")],
                cwd=str(root),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertFalse((root / "pwned").exists())

            wrapper = home / ".local" / "bin" / "opencode"
            shim = home / ".local" / "bin" / "cheapest-provider"
            for path in (wrapper, shim):
                self.assertTrue(path.exists())
                syntax = subprocess.run(
                    ["/bin/bash", "-n", str(path)],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                self.assertEqual(syntax.returncode, 0, syntax.stderr)

            cfg = home / ".config" / "opencode" / "opencode.jsonc"
            self.assertEqual(cfg.stat().st_mode & 0o777, 0o600)

            version = subprocess.run(
                [str(shim), "--version"],
                cwd=str(root),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            self.assertEqual(version.returncode, 0, version.stderr)
            self.assertIn("cheapest-provider", version.stdout)

            env["OPENCODE_SKIP_CHEAPEST_CHECK"] = "1"
            true_bin = shutil.which("true")
            self.assertIsNotNone(true_bin)
            env["OPENCODE_REAL_BIN"] = true_bin
            run = subprocess.run(
                [str(wrapper)],
                cwd=str(root),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            self.assertFalse((root / "pwned").exists())


if __name__ == "__main__":
    unittest.main()
