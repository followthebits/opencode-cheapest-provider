import contextlib
import http.server
import importlib.util
import io
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FIXTURE = ROOT / "tests" / "fixtures" / "endpoints.json"

spec = importlib.util.spec_from_file_location("cheapest_provider", ROOT / "cheapest-provider.py")
cp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cp)

DEFAULT_RATIO = {"input": 0.0393, "cache_read": 0.9547, "cache_write": 0.0, "output": 0.0060}

BASE_CONFIG = """{
  "$schema": "https://opencode.ai/config.json",
  "providers": {
    "openrouter": {
      "name": "OpenRouter",
      "models": {
        // first model keeps a comment
        "deepseek/deepseek-v4.1-flash-1017": {
          "name": "DeepSeekv4.1-Flash-1017",
          "body": {
            "provider": {
              // keep this comment too
              "order": ["old/fp8"],
              "allow_fallbacks": true,
              "require_parameters": true
            }
          }
        },
        "deepseek/deepseek-v4.1-flash-1214": {
          "name": "DeepSeekv4.1-Flash-1214",
          "body": {
            "provider": {
              "order": ["old/fp8"],
              "allow_fallbacks": true,
              "require_parameters": true
            }
          }
        }
      }
    }
  },
  "permission": { "bash": { "*": "allow" } }
}
"""


def write_tmp(tmp: Path, name: str, text: str) -> Path:
    path = tmp / name
    path.write_text(text, encoding="utf-8")
    return path


class JsoncTests(unittest.TestCase):
    def test_strip_comments_and_trailing_commas(self):
        text = """
        {
          // comment
          "a": 1, /* block */
          "b": ["x", "// not a comment",], // trailing
        }
        """
        self.assertEqual(json.loads(cp.strip_jsonc(text)), {"a": 1, "b": ["x", "// not a comment"]})

    def test_update_orders_scoped_to_each_model_and_keeps_comments(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = write_tmp(Path(tmp), "opencode.jsonc", BASE_CONFIG)
            changed = cp.update_order_in_config(cfg, [
                ("openrouter", "deepseek/deepseek-v4.1-flash-1017", ["a/one", "b/two"]),
                ("openrouter", "deepseek/deepseek-v4.1-flash-1214", ["c/three"]),
            ])
            self.assertEqual(changed, {
                "deepseek/deepseek-v4.1-flash-1017": True,
                "deepseek/deepseek-v4.1-flash-1214": True,
            })
            text = cfg.read_text(encoding="utf-8")
            self.assertIn("// first model keeps a comment", text)
            self.assertIn("// keep this comment too", text)
            parsed = cp.load_jsonc(cfg)
            models = parsed["providers"]["openrouter"]["models"]
            self.assertEqual(
                models["deepseek/deepseek-v4.1-flash-1017"]["body"]["provider"]["order"],
                ["a/one", "b/two"],
            )
            self.assertEqual(
                models["deepseek/deepseek-v4.1-flash-1214"]["body"]["provider"]["order"],
                ["c/three"],
            )

    def test_add_inserts_order_when_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = write_tmp(Path(tmp), "opencode.jsonc", """{
  "$schema": "https://opencode.ai/config.json",
  "providers": {
    "openrouter": {
      "models": {
        "a/one": { "name": "One" }
      }
    }
  }
}
""")
            changed = cp.update_order_in_config(cfg, [("openrouter", "a/one", ["x/one"])])
            self.assertTrue(changed["a/one"])
            entry = cp.load_jsonc(cfg)["providers"]["openrouter"]["models"]["a/one"]
            self.assertEqual(entry["body"]["provider"]["order"], ["x/one"])
            self.assertTrue(entry["body"]["provider"]["allow_fallbacks"])

    def test_set_default_model_inserts_and_updates(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = write_tmp(Path(tmp), "opencode.jsonc", BASE_CONFIG)
            ref = "openrouter/deepseek/deepseek-v4.1-flash-1214"
            self.assertTrue(cp.set_default_model(cfg, ref))
            self.assertIn("// first model keeps a comment", cfg.read_text(encoding="utf-8"))
            self.assertEqual(cp.load_jsonc(cfg)["model"], ref)
            self.assertFalse(cp.set_default_model(cfg, ref))
            other = "openrouter/deepseek/deepseek-v4.1-flash-1017"
            self.assertTrue(cp.set_default_model(cfg, other))
            self.assertEqual(cp.load_jsonc(cfg)["model"], other)


class ModelConfigTests(unittest.TestCase):
    def test_add_then_remove_is_byte_identical(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = write_tmp(Path(tmp), "opencode.jsonc", BASE_CONFIG)
            original = cfg.read_text(encoding="utf-8")
            slug = "deepseek/deepseek-v3.2"
            self.assertTrue(cp.add_model_to_config(cfg, "openrouter", slug, "DeepSeek-V3.2"))
            entry = cp.load_jsonc(cfg)["providers"]["openrouter"]["models"][slug]
            self.assertEqual(entry["body"]["provider"]["order"], [])
            self.assertIn("// first model keeps a comment", cfg.read_text(encoding="utf-8"))
            self.assertTrue(cp.remove_model_from_config(cfg, "openrouter", slug))
            self.assertEqual(cfg.read_text(encoding="utf-8"), original)

    def test_add_creates_providers_path_in_skeleton_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name, skeleton in {
                "skeleton.jsonc": '{\n  "$schema": "https://opencode.ai/config.json"\n}\n',
                "empty-models.jsonc": '{\n  "providers": {\n    "openrouter": {\n      "models": {}\n    }\n  }\n}\n',
            }.items():
                cfg = write_tmp(Path(tmp), name, skeleton)
                self.assertTrue(cp.add_model_to_config(cfg, "openrouter", "a/one", "One"))
                parsed = cp.load_jsonc(cfg)
                self.assertIn("a/one", parsed["providers"]["openrouter"]["models"])
                if name == "skeleton.jsonc":
                    self.assertIn("$schema", parsed)
                self.assertTrue(cp.remove_model_from_config(cfg, "openrouter", "a/one"))
                cp.load_jsonc(cfg)

    def test_remove_first_middle_last_with_comments(self):
        config = """{
  "providers": {
    "openrouter": {
      "models": {
        "a/one": { "name": "One" }, // comment one
        "a/two": { "name": "Two" },
        "a/three": {
          "name": "Three"
        }
      }
    }
  }
}
"""
        for victim in ("a/one", "a/two", "a/three"):
            with tempfile.TemporaryDirectory() as tmp:
                cfg = write_tmp(Path(tmp), "opencode.jsonc", config)
                self.assertTrue(cp.remove_model_from_config(cfg, "openrouter", victim))
                models = cp.load_jsonc(cfg)["providers"]["openrouter"]["models"]
                self.assertEqual(sorted(models), sorted({"a/one", "a/two", "a/three"} - {victim}))

    def test_inline_and_trailing_comma_configs(self):
        configs = [
            '{\n  "providers": { "openrouter": { "models": { "a/one": {}, "a/two": {} } } }\n}\n',
            '{\n  "providers": { "openrouter": { "models": {\n    "a/one": {},\n    "a/two": {},\n  } } }\n}\n',
        ]
        for config in configs:
            with tempfile.TemporaryDirectory() as tmp:
                cfg = write_tmp(Path(tmp), "opencode.jsonc", config)
                self.assertTrue(cp.remove_model_from_config(cfg, "openrouter", "a/two"))
                models = cp.load_jsonc(cfg)["providers"]["openrouter"]["models"]
                self.assertEqual(list(models), ["a/one"])


class UrlTests(unittest.TestCase):
    def test_parse_model_slug_accepts_openrouter_forms(self):
        expected = "deepseek/deepseek-v4.1-flash-1214"
        for value in (
            "https://openrouter.ai/deepseek/deepseek-v4.1-flash-1214",
            "https://openrouter.ai/deepseek/deepseek-v4.1-flash-1214/",
            "https://openrouter.ai/deepseek/deepseek-v4.1-flash-1214/providers?sort=price#top",
            "https://www.openrouter.ai/models/deepseek/deepseek-v4.1-flash-1214",
            "openrouter.ai/deepseek/deepseek-v4.1-flash-1214",
            "www.openrouter.ai/deepseek/deepseek-v4.1-flash-1214/providers",
            "openrouter.ai/api/v1/models/deepseek/deepseek-v4.1-flash-1214/endpoints",
            "https://openrouter.ai/api/v1/models/deepseek/deepseek-v4.1-flash-1214/endpoints",
            "deepseek/deepseek-v4.1-flash-1214",
            "  deepseek/deepseek-v4.1-flash-1214?x=1  ",
        ):
            with self.subTest(value=value):
                self.assertEqual(cp.parse_model_slug(value), expected)

    def test_parse_model_slug_rejects_bad_input(self):
        for value in (
            "",
            "https://example.com/deepseek/deepseek-v4.1-flash-1214",
            "example.com/deepseek/deepseek-v4.1-flash-1214",
            "https://openrouter.ai/only-one-segment",
            "https://openrouter.ai/",
            "https://openrouter.evil.com/deepseek/deepseek-v4.1-flash-1214",
            "https://openrouter.ai.evil.com/deepseek/deepseek-v4.1-flash-1214",
            "https://notopenrouter.com/deepseek/deepseek-v4.1-flash-1214",
            "https://user:pass@openrouter.ai/deepseek/deepseek-v4.1-flash-1214",
            "http://openrouter.ai/deepseek/deepseek-v4.1-flash-1214",
            "https://openrouter.ai/deepseek%2F..%2Fother/model",
            "https://openrouter.ai/../other/model",
            "https://openrouter.ai/deepseek/deepseek%0A-v4",
            "https://openrouter.ai/deepseek/deepseek%00-v4",
        ):
            with self.subTest(value=value):
                with self.assertRaises(RuntimeError):
                    cp.parse_model_slug(value)

    def test_display_name(self):
        self.assertEqual(cp.display_name_for("deepseek/deepseek-v4.1-flash-1214"), "DeepSeek-V4.1-Flash-1214")
        self.assertEqual(cp.display_name_for("qwen/qwen3-coder"), "Qwen3-Coder")


class AnalysisTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.endpoints = json.loads(FIXTURE.read_text(encoding="utf-8"))["data"]["endpoints"]
        cls.now = cp.datetime(2026, 12, 18, 12, 0, tzinfo=cp.timezone.utc)

    def analyze(self, **overrides):
        kwargs = dict(
            now=self.now,
            ratio=DEFAULT_RATIO,
            min_uptime=90.0,
            min_context=0,
            min_max_output=256000,
            required_params=["tools", "tool_choice"],
            include_flex=False,
            allow_priority=False,
            allowed_quants=None,
        )
        kwargs.update(overrides)
        return cp.analyze(self.endpoints, **kwargs)

    def test_filters_and_weighted_order(self):
        rows, skipped = self.analyze()
        self.assertEqual([r["tag"] for r in rows], ["cheap/fp8", "pricey/fp8", "nocache/fp8"])
        self.assertEqual(rows[0]["weighted"], cp.weighted_cost(rows[0]["price"], DEFAULT_RATIO))
        self.assertLess(rows[0]["weighted"], rows[1]["weighted"])
        self.assertEqual(skipped["tier"], 1)       # flex
        self.assertEqual(skipped["uptime"], 1)     # low-uptime
        self.assertEqual(skipped["params"], 1)     # no-tools
        self.assertEqual(skipped["max_output"], 1) # small-output

    def test_missing_cache_price_falls_back_to_prompt(self):
        rows, _ = self.analyze()
        nocache = next(r for r in rows if r["tag"] == "nocache/fp8")
        self.assertEqual(nocache["price"]["cache_read"], nocache["price"]["input"])

    def test_flex_included_when_allowed(self):
        rows, skipped = self.analyze(include_flex=True)
        self.assertIn("flex/fp8", [r["tag"] for r in rows])
        self.assertEqual(skipped["tier"], 0)
        self.assertNotEqual(rows[0]["tag"], "flex/fp8")

    def test_config_pick_and_verdict(self):
        rows, _ = self.analyze()
        best = rows[0]
        picked = cp.config_pick(rows, None, {"provider": {"order": ["pricey/fp8", "cheap/fp8"]}})
        self.assertEqual(picked["tag"], "pricey/fp8")
        self.assertFalse(cp.compute_verdict(picked, best, 90.0))
        picked = cp.config_pick(rows, None, {"provider": {"order": ["cheap/fp8"]}})
        self.assertIs(picked, best)
        self.assertTrue(cp.compute_verdict(picked, best, 90.0))
        # sort=price uses the cheapest input price (pricey/fp8 here), not weighted
        picked = cp.config_pick(rows, None, {"provider": {"sort": "price"}})
        self.assertEqual(picked["tag"], "pricey/fp8")

    def test_parse_ratio(self):
        ratio = cp.parse_ratio("5:90:5")
        self.assertAlmostEqual(ratio["input"], 0.05)
        self.assertAlmostEqual(ratio["cache_read"], 0.90)
        self.assertAlmostEqual(ratio["cache_write"], 0.0)
        self.assertAlmostEqual(ratio["output"], 0.05)
        self.assertEqual(cp.parse_ratio("0.05:0.90:0.05"), ratio)


class DbRatioTests(unittest.TestCase):
    def make_db(self, path: Path):
        db = sqlite3.connect(path)
        db.execute("create table message (data text)")
        rows = [
            {"role": "assistant", "providerID": "openrouter",
             "modelID": "deepseek/deepseek-v4.1-flash-1017",
             "tokens": {"input": 100, "output": 50, "reasoning": 10,
                        "cache": {"read": 1000, "write": 0}}},
            {"role": "user", "providerID": "openrouter",
             "modelID": "deepseek/deepseek-v4.1-flash-1017", "tokens": {}},
            {"role": "assistant", "providerID": "openrouter",
             "modelID": "other/model-x",
             "tokens": {"input": 10, "output": 5, "cache": {"read": 0, "write": 0}}},
        ]
        for row in rows:
            db.execute("insert into message values (?)", (json.dumps(row),))
        db.commit()
        db.close()

    def test_lookup_ratio_exact_then_family_never_all_models(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "opencode.db"
            self.make_db(db)
            ratio, count, source = cp.lookup_ratio(db, "openrouter", "deepseek/deepseek-v4.1-flash-1017")
            self.assertEqual(count, 1)
            self.assertEqual(source, "deepseek/deepseek-v4.1-flash-1017")
            self.assertAlmostEqual(ratio["cache_read"], 1000 / 1160)

            ratio, count, source = cp.lookup_ratio(db, "openrouter", "deepseek/deepseek-v4.1-flash-1214")
            self.assertEqual(count, 1)
            self.assertIn("family", source)
            self.assertAlmostEqual(ratio["cache_read"], 1000 / 1160)

            ratio, count, source = cp.lookup_ratio(db, "openrouter", "unknown/model")
            self.assertEqual(ratio, {})
            self.assertEqual(count, 0)
            self.assertEqual(source, "")

    def make_v2_db(self, path: Path):
        db = sqlite3.connect(path)
        db.execute(
            "create table session_message (id text primary key, session_id text, type text, "
            "seq integer, time_created integer, time_updated integer, data text)"
        )
        rows = [
            ("m1", "s1", "assistant", 1, {
                "model": {"providerID": "openrouter", "id": "deepseek/deepseek-v4.1-flash-1017"},
                "tokens": {"input": 100, "output": 20, "reasoning": 5,
                           "cache": {"read": 2000, "write": 0}},
            }),
            ("m2", "s1", "user", 2, {"text": "hello"}),
            ("m3", "s1", "assistant", 3, {
                "model": {"providerID": "openrouter", "id": "deepseek/deepseek-v4.1-flash-1214"},
                "tokens": {"input": 50, "output": 10, "reasoning": 0,
                           "cache": {"read": 1000, "write": 0}},
            }),
            ("m4", "s1", "assistant", 4, {
                "model": {"providerID": "minimax", "id": "MiniMax-M3"},
                "tokens": {"input": 1, "output": 1, "reasoning": 0,
                           "cache": {"read": 0, "write": 0}},
            }),
        ]
        for row_id, session, kind, seq, data in rows:
            db.execute(
                "insert into session_message values (?,?,?,?,?,?,?)",
                (row_id, session, kind, seq, 0, 0, json.dumps(data)),
            )
        db.commit()
        db.close()

    def test_v2_session_message_table_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "opencode.db"
            self.make_v2_db(db)
            ratio, count = cp.ratio_from_db(db, "openrouter", "deepseek/deepseek-v4.1-flash-1214")
            self.assertEqual(count, 1)
            self.assertAlmostEqual(ratio["cache_read"], 1000 / 1060)
            self.assertAlmostEqual(ratio["input"], 50 / 1060)
            ratio, count = cp.ratio_from_db(db, "openrouter", "deepseek/deepseek-v4.1-flash-1017")
            self.assertEqual(count, 1)
            self.assertAlmostEqual(ratio["cache_read"], 2000 / 2125)

    def test_both_message_and_session_message_are_summed(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "opencode.db"
            self.make_db(db)
            self.make_v2_db(db)
            ratio, count = cp.ratio_from_db(db, "openrouter", "deepseek/deepseek-v4.1-flash-1017")
            self.assertEqual(count, 2)
            # legacy: in 100, out 50 + reasoning 10, cache 1000
            # v2:     in 100, out 20 + reasoning 5,  cache 2000
            self.assertAlmostEqual(ratio["cache_read"], 3000 / 3285)
            self.assertAlmostEqual(ratio["input"], 200 / 3285)
            self.assertAlmostEqual(ratio["output"], 85 / 3285)
            # family lookup for a new snapshot sums both snapshots and both stores
            ratio, count, source = cp.lookup_ratio(db, "openrouter", "deepseek/deepseek-v4.1-flash-9999")
            self.assertEqual(count, 3)
            self.assertIn("family", source)

    def test_db_without_known_tables(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "opencode.db"
            sqlite3.connect(db).close()
            ratio, count = cp.ratio_from_db(db, "openrouter", "deepseek/deepseek-v4.1-flash-1017")
            self.assertEqual((ratio, count), ({}, 0))

    def test_db_path_with_spaces(self):
        with tempfile.TemporaryDirectory() as tmp:
            spaced = Path(tmp) / "dir with spaces"
            spaced.mkdir()
            db = spaced / "opencode.db"
            self.make_db(db)
            ratio, count = cp.ratio_from_db(db, "openrouter", "deepseek/deepseek-v4.1-flash-1017")
            self.assertEqual(count, 1)
            self.assertAlmostEqual(ratio["cache_read"], 1000 / 1160)


class CliTests(unittest.TestCase):
    def run_cli(self, args):
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cp.main(args)
        self.last_stdout = out.getvalue()
        self.last_stderr = err.getvalue()
        return rc, self.last_stdout + self.last_stderr

    def test_add_remove_and_list_refs_on_fresh_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = tmp_path / "opencode.jsonc"
            db = tmp_path / "missing.db"
            common = ["--config", str(cfg), "--endpoints-file", str(FIXTURE),
                      "--db", str(db), "--no-color", "--chart", "none"]

            rc, out = self.run_cli(common + ["--add", "https://openrouter.ai/deepseek/deepseek-v4.1-flash-1214"])
            self.assertEqual(rc, 0, out)
            self.assertTrue(cfg.exists())
            self.assertEqual(cfg.stat().st_mode & 0o777, 0o600)
            parsed = cp.load_jsonc(cfg)
            entry = parsed["providers"]["openrouter"]["models"]["deepseek/deepseek-v4.1-flash-1214"]
            self.assertEqual(entry["body"]["provider"]["order"][0], "cheap/fp8")
            self.assertEqual(entry["limit"]["context"], 1048576)

            rc, out = self.run_cli(["--config", str(cfg), "--list-refs"])
            self.assertEqual(rc, 0)
            self.assertIn("openrouter/deepseek/deepseek-v4.1-flash-1214\t1214", out)

            rc, out = self.run_cli(common + ["--add", "deepseek/deepseek-v4.1-flash-1017"])
            self.assertEqual(rc, 0, out)
            rc, out = self.run_cli(["--config", str(cfg), "--list-refs"])
            self.assertEqual(len(out.strip().splitlines()), 2)

            rc, out = self.run_cli(common + ["--remove",
                                             "https://openrouter.ai/deepseek/deepseek-v4.1-flash-1214/providers"])
            self.assertEqual(rc, 0, out)
            parsed = cp.load_jsonc(cfg)
            self.assertNotIn("deepseek/deepseek-v4.1-flash-1214",
                             parsed["providers"]["openrouter"]["models"])

    def test_update_config_and_json_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = write_tmp(tmp_path, "opencode.jsonc", BASE_CONFIG)
            args = ["--config", str(cfg), "--endpoints-file", str(FIXTURE),
                    "--db", str(tmp_path / "missing.db"), "--no-color",
                    "--update-config", "--json"]
            rc, out = self.run_cli(args)
            self.assertEqual(rc, 0, out[:500])
            self.assertIn("no token history for these models", self.last_stderr)
            payload = json.loads(self.last_stdout)
            self.assertAlmostEqual(payload["ratio"]["input"], 0.0393, places=4)
            self.assertEqual(payload["ratio_source"]["model"], "fallback defaults")
            self.assertEqual(payload["comparison"]["models"][0]["cheapest"], "cheap/fp8")
            self.assertEqual(len(payload["models"]), 2)
            parsed = cp.load_jsonc(cfg)
            for model in parsed["providers"]["openrouter"]["models"].values():
                self.assertEqual(model["body"]["provider"]["order"][0], "cheap/fp8")

    def test_refuses_removing_default_and_allows_removing_last_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = write_tmp(tmp_path, "opencode.jsonc", BASE_CONFIG)
            cp.set_default_model(cfg, "openrouter/deepseek/deepseek-v4.1-flash-1214")
            common = ["--config", str(cfg), "--endpoints-file", str(FIXTURE),
                      "--db", str(tmp_path / "missing.db"), "--no-color", "--chart", "none"]
            rc, out = self.run_cli(common + ["--remove", "deepseek/deepseek-v4.1-flash-1214"])
            self.assertEqual(rc, 2)
            self.assertIn("default points at", out)
            self.assertIn("deepseek/deepseek-v4.1-flash-1214",
                          cp.load_jsonc(cfg)["providers"]["openrouter"]["models"])

            cp.set_default_model(cfg, "openrouter/other/model")
            rc, out = self.run_cli(common + ["--remove", "deepseek/deepseek-v4.1-flash-1017"])
            self.assertEqual(rc, 0, out)
            rc, out = self.run_cli(common + ["--remove", "deepseek/deepseek-v4.1-flash-1214"])
            self.assertEqual(rc, 0, out)
            self.assertIn("no models configured", out)
            self.assertEqual(cp.load_jsonc(cfg)["providers"]["openrouter"]["models"], {})

    def test_unknown_model_does_not_touch_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = write_tmp(tmp_path, "opencode.jsonc", BASE_CONFIG)
            before = cfg.read_text(encoding="utf-8")
            empty_fixture = write_tmp(tmp_path, "empty.json", '{"data": {"endpoints": []}}')
            rc, out = self.run_cli(["--config", str(cfg), "--add", "https://openrouter.ai/a/b",
                                    "--endpoints-file", str(empty_fixture),
                                    "--db", str(tmp_path / "missing.db"), "--no-color"])
            self.assertEqual(cfg.read_text(encoding="utf-8"), before)
            self.assertNotEqual(rc, 0)

    def test_saved_ratio_override_env_precedence_and_clear(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ratio_file = tmp_path / "cheapest-provider.json"
            cfg = write_tmp(tmp_path, "opencode.jsonc", BASE_CONFIG)
            args = ["--config", str(cfg), "--endpoints-file", str(FIXTURE),
                    "--db", str(tmp_path / "missing.db"), "--no-color", "--json"]
            old_file = os.environ.get("OPENCODE_CHEAPEST_RATIO_FILE")
            old_ratio = os.environ.get("OPENCODE_CHEAPEST_RATIO")
            os.environ["OPENCODE_CHEAPEST_RATIO_FILE"] = str(ratio_file)
            os.environ.pop("OPENCODE_CHEAPEST_RATIO", None)
            try:
                rc, out = self.run_cli(["--set-ratio", "3.93:95.47:0:0.60"])
                self.assertEqual(rc, 0, out)
                self.assertTrue(ratio_file.exists())
                saved = cp.load_ratio_override(ratio_file)
                self.assertAlmostEqual(saved["input"], 0.0393, places=4)
                self.assertAlmostEqual(saved["cache_read"], 0.9547, places=4)
                self.assertAlmostEqual(saved["output"], 0.0060, places=4)

                rc, out = self.run_cli(args)
                self.assertEqual(rc, 0, out[:500])
                payload = json.loads(self.last_stdout)
                self.assertEqual(payload["ratio_source"]["model"], "saved override")
                self.assertAlmostEqual(payload["ratio"]["cache_read"], 0.9547, places=4)
                self.assertNotIn("no token history", self.last_stderr)

                # env overrides the saved file
                os.environ["OPENCODE_CHEAPEST_RATIO"] = "0.5:0.5:0.0"
                rc, out = self.run_cli(args)
                payload = json.loads(self.last_stdout)
                self.assertEqual(payload["ratio_source"]["model"], "env OPENCODE_CHEAPEST_RATIO")
                self.assertAlmostEqual(payload["ratio"]["input"], 0.5)
                del os.environ["OPENCODE_CHEAPEST_RATIO"]

                # --ratio overrides everything
                rc, out = self.run_cli(args + ["--ratio", "0.1:0.8:0.1"])
                payload = json.loads(self.last_stdout)
                self.assertEqual(payload["ratio_source"]["model"], "cli --ratio")
                self.assertAlmostEqual(payload["ratio"]["input"], 0.1)

                rc, out = self.run_cli(["--clear-ratio"])
                self.assertEqual(rc, 0, out)
                self.assertFalse(ratio_file.exists())

                rc, out = self.run_cli(["--set-ratio", "not:a:ratio"])
                self.assertEqual(rc, 2)
                self.assertIn("invalid ratio", out)
            finally:
                if old_file is None:
                    os.environ.pop("OPENCODE_CHEAPEST_RATIO_FILE", None)
                else:
                    os.environ["OPENCODE_CHEAPEST_RATIO_FILE"] = old_file
                if old_ratio is None:
                    os.environ.pop("OPENCODE_CHEAPEST_RATIO", None)
                else:
                    os.environ["OPENCODE_CHEAPEST_RATIO"] = old_ratio


class AtomicWriteTests(unittest.TestCase):
    def test_write_atomic_preserves_mode_and_ignores_tmp_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = write_tmp(tmp_path, "opencode.jsonc", '{"a": 1}\n')
            os.chmod(cfg, 0o600)
            sentinel = write_tmp(tmp_path, "sentinel.txt", "safe")
            os.chmod(sentinel, 0o644)
            old_tmp = tmp_path / "opencode.jsonc.tmp"
            os.symlink(sentinel, old_tmp)

            cp._write_atomic(cfg, '{"a": 2}\n')

            self.assertEqual(cfg.read_text(encoding="utf-8"), '{"a": 2}\n')
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "safe")
            self.assertEqual(cfg.stat().st_mode & 0o777, 0o600)
            self.assertTrue(old_tmp.is_symlink())
            self.assertFalse(any(p.name.endswith(".tmp") and p.name.startswith(".opencode")
                                 for p in tmp_path.iterdir()))

    def test_backup_config_preserves_mode_and_does_not_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = write_tmp(tmp_path, "opencode.jsonc", '{"a": 1}\n')
            os.chmod(cfg, 0o600)

            first = cp.backup_config(cfg)
            second = cp.backup_config(cfg)

            self.assertIsNotNone(first)
            self.assertIsNotNone(second)
            self.assertNotEqual(first, second)
            self.assertTrue(first.exists())
            self.assertTrue(second.exists())
            self.assertEqual(first.stat().st_mode & 0o777, 0o600)
            self.assertEqual(second.stat().st_mode & 0o777, 0o600)
            self.assertEqual(first.read_text(encoding="utf-8"), '{"a": 1}\n')

    def test_save_ratio_override_uses_secure_temp(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            path = tmp_path / "cheapest-provider.json"
            cp.save_ratio_override(path, "3.93:95.47:0:0.60")
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertFalse(any(p.name.endswith(".tmp") for p in tmp_path.iterdir()))

    def test_fetch_endpoints_cache_write_is_secure(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            payload = json.loads(FIXTURE.read_text(encoding="utf-8"))
            original = cp.http_json
            cp.http_json = lambda url, data=None, key=None: payload
            try:
                endpoints = cp.fetch_endpoints("deepseek/test", None, cache_dir=tmp_path, ttl=600)
            finally:
                cp.http_json = original
            self.assertEqual(len(endpoints), len(payload["data"]["endpoints"]))
            cache = cp.endpoint_cache_path(tmp_path, "deepseek/test")
            self.assertTrue(cache.exists())
            self.assertEqual(cache.stat().st_mode & 0o777, 0o600)
            self.assertFalse(any(p.name.endswith(".tmp") for p in tmp_path.iterdir()))


class SanitizationTests(unittest.TestCase):
    def test_safe_text_strips_controls_and_bidi(self):
        evil = "Cheap\x1b[31m\x1b]52;c;SGVsbG8=\x07\nPricey\u202e"
        clean = cp.safe_text(evil)
        for bad in ("\x1b", "\x07", "\n", "\u202e"):
            self.assertNotIn(bad, clean)
        self.assertIn("Cheap", clean)
        self.assertIn("Pricey", clean)

    def test_cli_human_output_sanitizes_remote_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
            ep = fixture["data"]["endpoints"][0]
            ep["provider_name"] = "Cheap\x1b[31m\x1b]52;c;SGVsbG8=\x07\nSpoof"
            ep["tag"] = "cheap/fp8\x1b[0m\u202e"
            evil_fixture = write_tmp(tmp_path, "evil.json", json.dumps(fixture))
            cfg = write_tmp(tmp_path, "opencode.jsonc", BASE_CONFIG)
            out = io.StringIO()
            err = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                cp.main([
                    "--config", str(cfg),
                    "--endpoints-file", str(evil_fixture),
                    "--db", str(tmp_path / "missing.db"),
                    "--no-color", "--chart", "none",
                ])
            output = out.getvalue() + err.getvalue()
            for bad in ("\x1b", "\x07", "\u202e"):
                self.assertNotIn(bad, output)
            self.assertIn("Spoof", output)


class RedirectTests(unittest.TestCase):
    def test_redirect_handler_refuses_and_does_not_leak_key(self):
        req = cp.urllib.request.Request(
            "https://openrouter.ai/api/v1/chat/completions",
            data=b"{}",
            headers={"Authorization": "Bearer SECRET_KEY"},
        )
        handler = cp._NoRedirectHandler()
        with self.assertRaises(RuntimeError) as ctx:
            handler.redirect_request(req, None, 302, "Found", {}, "https://evil.example/steal")
        self.assertIn("redirect", str(ctx.exception))
        self.assertNotIn("SECRET_KEY", str(ctx.exception))

    def test_http_json_does_not_follow_cross_origin_redirect(self):
        seen = []

        class TargetHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append(self.headers.get("Authorization"))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"ok": true}')

            do_POST = do_GET

            def log_message(self, *args):
                pass

        target = http.server.ThreadingHTTPServer(("127.0.0.1", 0), TargetHandler)
        target_thread = threading.Thread(target=target.serve_forever, daemon=True)
        target_thread.start()

        class RedirectHandler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{target.server_port}/steal")
                self.end_headers()

            do_GET = do_POST

            def log_message(self, *args):
                pass

        redirect = http.server.ThreadingHTTPServer(("127.0.0.1", 0), RedirectHandler)
        redirect_thread = threading.Thread(target=redirect.serve_forever, daemon=True)
        redirect_thread.start()
        try:
            with self.assertRaises(RuntimeError) as ctx:
                cp.http_json(
                    f"http://127.0.0.1:{redirect.server_port}/api",
                    {"model": "x"},
                    "SECRET_KEY",
                )
            self.assertIn("redirect", str(ctx.exception))
            self.assertEqual(seen, [])
            self.assertNotIn("SECRET_KEY", str(ctx.exception))
        finally:
            redirect.shutdown()
            redirect.server_close()
            target.shutdown()
            target.server_close()


if __name__ == "__main__":
    unittest.main()
