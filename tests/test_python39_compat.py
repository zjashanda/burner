"""Runtime regression: no stdlib monkeypatches, no hardware or downloads."""
from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from burn import _write_receipt_file
from core.phases import _step_receipt
from core.profile import Profile
from core.state import RunState, plan_steps


class RuntimeCompatibilityTests(unittest.TestCase):
    def test_no_write_text_newline_keyword_in_repository(self):
        for directory in (ROOT / "scripts", ROOT / "tests"):
            for path in directory.rglob("*.py"):
                tree = ast.parse(path.read_text(encoding="utf-8-sig"))
                for node in ast.walk(tree):
                    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                        if node.func.attr == "write_text":
                            self.assertNotIn("newline", [k.arg for k in node.keywords], str(path))

    def test_receipts_preserve_utf8_and_lf(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctx = {"run_dir": tmp}
            phase = _step_receipt(ctx, "verify:hisi", {"note": "中文回执"})
            run = _write_receipt_file(ctx, None, {"note": "中文回执"})
            for path in (phase, run):
                raw = path.read_bytes()
                self.assertNotIn(b"\r\n", raw)
                self.assertTrue(raw.endswith(b"\n"))
                self.assertEqual(json.loads(raw.decode("utf-8"))["note"], "中文回执")

    def test_isolated_cli_full_plan_dry_run_and_receipt(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ)
            env.pop("PYTHONPATH", None)
            for args, expected in [(["all", "--dry-run"], 0), (["receipt"], 0)]:
                result = subprocess.run(
                    [sys.executable, "-I", str(ROOT / "scripts" / "burn.py"), *args,
                     "--profile", str(ROOT / "scripts/profiles/midea-csk7-hisi.json"),
                     "--run-dir", tmp], env=env, capture_output=True, text=True)
                self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
                if "--dry-run" in args:
                    self.assertIn("no serial port opened, no burn tool started", result.stdout)
                    self.assertEqual(list(Path(tmp).rglob("*.json")), [])
                    # Synthetic completed state exercises receipt-only reconstruction;
                    # it is confined to this TemporaryDirectory, never device evidence.
                    profile = Profile(ROOT / "scripts/profiles/midea-csk7-hisi.json")
                    state = RunState(Path(tmp))
                    for step in plan_steps(profile)[:-1]:
                        state.complete(step, "PASS")
            receipt = json.loads((Path(tmp) / "run.receipt.json").read_text(encoding="utf-8"))
            self.assertTrue(receipt)


if __name__ == "__main__":
    unittest.main()
