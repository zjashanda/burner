"""Lock burner asset naming and T2B port documentation to measured values."""
from __future__ import annotations

import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class BurnerDocsAlignmentTests(unittest.TestCase):
    def test_asset_manifest_has_no_legacy_t2a_ids(self):
        manifest = json.loads((ROOT / "assets" / "manifest.json").read_text(encoding="utf-8"))
        legacy = [item.get("id") for item in manifest.get("assets", []) if str(item.get("id", "")).startswith("t2a-")]
        self.assertEqual(legacy, [], "assets/manifest.json must not carry T2A bench aliases")

    def test_t2b_profile_port_reference_is_measured(self):
        profile = json.loads(
            (ROOT / "scripts" / "profiles" / "venusws63-pvm1003-t2b.json").read_text(encoding="utf-8")
        )
        self.assertEqual(profile["board"], "Midea VenusA+WS63 T2B")
        note = str(profile["port_map_reference"]["note"])
        for port in ("COM13", "COM10", "COM9"):
            self.assertIn(port, note)
        self.assertIn("old COM8/5/3 is stale", note)

    def test_skill_points_to_port_map_reference(self):
        text = (ROOT / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("port_map_reference", text)
        self.assertNotIn("control COM8、VenusA COM5、WS63 COM3", text)
        self.assertNotIn("独占 boot strap 与 COM3", text)

    def test_contract_table_matches_measured_t2b_ports(self):
        text = (ROOT / "references" / "profile-contract.md").read_text(encoding="utf-8")
        self.assertIn("COM13@115200", text)
        self.assertIn("COM10@921600", text)
        self.assertIn("COM9@921600", text)
        self.assertNotIn("| 控制串口 | COM8@115200 |", text)

    def test_index_judgement_uses_port_map_reference(self):
        payload = json.loads((ROOT / "index" / "index.json").read_text(encoding="utf-8"))
        items = [
            str(entry.get("item", ""))
            for workflow in payload.get("workflows", [])
            for entry in workflow.get("judgement_items", [])
        ]
        self.assertTrue(any("port_map_reference" in item for item in items))
        self.assertFalse(any("COM8/COM5/COM3" in item for item in items))


if __name__ == "__main__":
    unittest.main()
