"""arcs/cskburn driver, profile and asset registration tests.

No hardware, no network. The tool output is the NOAH-697 fixture. The test
suite blocks serial access process-wide in conftest.py.
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from core.assets import Assets  # noqa: E402
from core import phases as phases_module  # noqa: E402
from core.bench import BenchError  # noqa: E402
from core.phases import (cskburn_argv, cskburn_burn_checks, parse_cskburn_md5,  # noqa: E402
                         parse_cskburn_percent, parse_cskburn_range_bytes)
from core.profile import Profile, ProfileError  # noqa: E402
from core.state import plan_steps  # noqa: E402

PROFILE = ROOT / "scripts" / "profiles" / "arcs-dooya.json"
ASSETS = ROOT / "assets" / "manifest.json"

TOOL_SHA = "2a875d41f13a6226e663e74641a0e3bd898aa283bd9b63a476036398023d81e0"
FW_SHA = "35d119e0a799316027132a84da6ef2707a56143ffb32dc415eb50b68f4c9749b"
DEVICE_MD5 = "6b35a69f28a3a7623a025dd18f7641f8"

#: Trimmed from NOAH-697 result/202612211009/burn_logs/cskburn.log.
TOOL_OUTPUT = "\n".join([
    "Partition 1: 0x00000000 (4433.44 KB) - fw.bin",
    "Waiting for device...",
    "Entering update mode...",
    "Detected flash size: 16 MB",
    "Erasing region 0x00000000-0x00455000...",
    "Burning partition 1/1... (0x00000000, 4433.44 KB)",
    "4432.00 KB / 4433.44 KB (99.97%)  4433.44 KB / 4433.44 KB (100.00%)",
    f"md5 (0x00000000-0x004545C0): {DEVICE_MD5}",
    "Resetting...",
    "Finished",
])

BURN = {
    "success_markers": ["Finished"],
    "expected_md5": DEVICE_MD5,
    "expected_write_bytes": 4539840,
}


def load_raw(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def write_variant(raw: dict) -> Path:
    tmp = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8")
    json.dump(raw, tmp, ensure_ascii=False)
    tmp.close()
    return Path(tmp.name)


class ArcsEvidenceTests(unittest.TestCase):
    def test_fixture_passes_every_graded_item(self):
        report = cskburn_burn_checks(BURN, TOOL_OUTPUT, 0)
        self.assertTrue(report["ok"])
        self.assertEqual(report["progress_percent"], 100.0)
        self.assertEqual(report["device_md5"], DEVICE_MD5)
        self.assertEqual(report["range_bytes"], 4539840)
        self.assertEqual(set(report["checks"].values()), {True})

    def test_parsers_are_last_value_wins(self):
        self.assertEqual(parse_cskburn_percent("1.00%  100.00%"), 100.0)
        self.assertEqual(parse_cskburn_md5(TOOL_OUTPUT), DEVICE_MD5)
        self.assertEqual(parse_cskburn_range_bytes(TOOL_OUTPUT), 4539840)
        self.assertIsNone(parse_cskburn_percent("no progress"))
        self.assertIsNone(parse_cskburn_md5("no md5"))
        self.assertIsNone(parse_cskburn_range_bytes("no range"))

    def test_missing_finished_is_fail(self):
        report = cskburn_burn_checks(BURN, TOOL_OUTPUT.replace("Finished", "Done"), 0)
        self.assertFalse(report["ok"])
        self.assertFalse(report["checks"]["finished"])

    def test_md5_or_bytes_mismatch_is_fail(self):
        bad_md5 = dict(BURN, expected_md5="0" * 32)
        bad_bytes = dict(BURN, expected_write_bytes=4539841)
        self.assertFalse(cskburn_burn_checks(bad_md5, TOOL_OUTPUT, 0)["ok"])
        self.assertFalse(cskburn_burn_checks(bad_bytes, TOOL_OUTPUT, 0)["ok"])

    def test_nonzero_exit_is_fail(self):
        report = cskburn_burn_checks(BURN, TOOL_OUTPUT, 1)
        self.assertFalse(report["ok"])
        self.assertFalse(report["checks"]["exit_zero"])


class ArcsPlatformTests(unittest.TestCase):
    def test_windows_is_refused_before_any_device_action(self):
        ctx_args = {"profile": Profile(PROFILE), "assets": object()}
        with mock.patch.object(phases_module.os, "name", "nt"):
            with self.assertRaises(BenchError) as ctx:
                phases_module._burn_arcs(ctx_args, object())
        self.assertIn("requires os=linux", str(ctx.exception))
        self.assertIn("node is windows", str(ctx.exception))


class ArcsProfileTests(unittest.TestCase):
    def test_profile_is_measured_linux_only(self):
        profile = Profile(PROFILE)
        self.assertEqual(profile.name, "arcs-dooya")
        self.assertEqual(profile.status, "measured")
        self.assertEqual(profile.family, "generic")
        self.assertEqual(profile.chip("arcs").driver, "external-tool")
        self.assertEqual(profile.chip("arcs").log_port, "/dev/ttyACM0")
        self.assertEqual(profile.chip("arcs").transport["burn_port"], "/dev/ttyACM5")
        self.assertEqual(profile.raw["runtime"]["os"], "linux")
        self.assertTrue(profile.raw["runtime"]["windows_forbidden_reason"])

    def test_plan_is_preflight_burn_verify_receipt(self):
        self.assertEqual(plan_steps(Profile(PROFILE)),
                         ["preflight", "burn:arcs", "verify:arcs", "receipt"])

    def test_argv_uses_b_for_serial_baud(self):
        chip = Profile(PROFILE).chip("arcs")
        argv = cskburn_argv(Path("cskburn"), chip, Path("fw.bin"))
        self.assertEqual(argv[0], "cskburn")
        self.assertEqual(argv[1:], [
            "-C", "arcs", "-s", "/dev/ttyACM5", "-b", "1500000",
            "--verify-all", "0x0", "fw.bin", "--unlock",
        ])
        self.assertNotIn("-u", argv)

    def test_missing_linux_runtime_is_refused(self):
        raw = load_raw(PROFILE)
        raw.pop("runtime", None)
        path = write_variant(raw)
        try:
            with self.assertRaises(ProfileError) as ctx:
                Profile(path)
            self.assertIn("runtime block", str(ctx.exception))
        finally:
            path.unlink()

    def test_non_serial_log_port_is_refused(self):
        raw = load_raw(PROFILE)
        raw["chips"][0]["transport"]["log_port"] = "not-a-port"
        path = write_variant(raw)
        try:
            with self.assertRaises(ProfileError):
                Profile(path)
        finally:
            path.unlink()


class ArcsAssetTests(unittest.TestCase):
    def test_tool_and_firmware_are_registered_with_exact_hashes(self):
        assets = Assets(ASSETS)
        assets.require(["arcs-cskburn", "arcs-dooya-fw-all-20261214-v1.0.1"])
        tool = assets.get("arcs-cskburn")
        firmware = assets.get("arcs-dooya-fw-all-20261214-v1.0.1")
        self.assertEqual(tool["sha256"], TOOL_SHA)
        self.assertEqual(tool["bytes"], 464488)
        self.assertEqual(tool["platform"], "linux-x86_64")
        self.assertEqual(firmware["sha256"], FW_SHA)
        self.assertEqual(firmware["bytes"], 4539840)


class ExternalToolOnboardingTests(unittest.TestCase):
    """A new tool needs a profile only; no new driver code."""

    def test_new_tool_profile_without_md5_is_accepted(self):
        raw = load_raw(PROFILE)
        burn = raw["chips"][0]["burn"]
        burn.pop("expected_md5", None)
        burn.pop("expected_write_bytes", None)
        burn.pop("require_progress", None)
        burn.pop("require_finished", None)
        burn["success_markers"] = ["ALL DONE"]
        path = write_variant(raw)
        try:
            profile = Profile(path)
            self.assertEqual(profile.chip("arcs").driver, "external-tool")
        finally:
            path.unlink()

    def test_missing_argv_template_is_refused(self):
        raw = load_raw(PROFILE)
        raw["chips"][0]["burn"].pop("argv_template", None)
        path = write_variant(raw)
        try:
            with self.assertRaises(ProfileError) as ctx:
                Profile(path)
            self.assertIn("argv_template", str(ctx.exception))
        finally:
            path.unlink()

    def test_markers_only_grading_skips_md5(self):
        burn = {"success_markers": ["ALL DONE"]}
        report = cskburn_burn_checks(burn, "erase...\nALL DONE\n", 0,
                                     require_progress=False, require_finished=False)
        self.assertTrue(report["ok"])
        self.assertEqual(report["checks"], {"exit_zero": True, "markers": True})


if __name__ == "__main__":
    unittest.main()
