"""Midea profile is intentionally draft until PVM1003 measures the bench."""
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from core.profile import Profile, ProfileError  # noqa: E402
from core.state import plan_steps  # noqa: E402


class MideaProfileTests(unittest.TestCase):
    def setUp(self):
        self.path = ROOT / "scripts" / "profiles" / "midea-csk7-hisi.json"

    def test_draft_plan_has_csk7_boot_and_both_chips(self):
        profile = Profile(self.path)
        self.assertEqual(profile.raw["status"], "draft")
        self.assertEqual(plan_steps(profile), ["preflight", "boot:venusa", "burn:venusa", "verify:venusa", "burn:hisi", "verify:hisi", "receipt"])

    def test_draft_write_is_fail_closed(self):
        profile = Profile(self.path)
        self.assertEqual(profile.chips[0].transport["burn_port"], "COM0")
        self.assertEqual(profile.chips[0].burn["success_markers"], ["CONNECT WITH ROM SUCCESS", "MD5 CHECK SUCCESS", "FLASH DOWNLOAD SUCCESS"])


if __name__ == "__main__":
    unittest.main()
