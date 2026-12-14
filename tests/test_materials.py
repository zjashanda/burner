"""Task-local materials manifest tests. No hardware."""
from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from core.materials import MaterialsError, build_manifest  # noqa: E402


class MaterialsTests(unittest.TestCase):
    def test_manifest_records_real_bytes_sha_and_relative_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            image = root / "VenusA" / "fw.img"
            image.parent.mkdir()
            image.write_bytes(b"venusa-image")
            tool = root / "WS63" / "BurnTool.exe"
            tool.parent.mkdir()
            tool.write_bytes(b"burntool")
            out = root / "work" / "materials.json"
            report = build_manifest(root, [f"t2b-venusa-fw-img={image}", f"t2b-ws63-burntool-gold={tool}"],
                                    {"t2b-venusa-fw-img": "35.03.01.01.45.26.10.04.00.08"},
                                    out, issue="NOAH-TEST")
            payload = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(report["asset_count"], 2)
        by_id = {item["id"]: item for item in payload["assets"]}
        self.assertEqual(by_id["t2b-venusa-fw-img"]["bytes"], len(b"venusa-image"))
        self.assertEqual(by_id["t2b-venusa-fw-img"]["sha256"], hashlib.sha256(b"venusa-image").hexdigest())
        self.assertEqual(by_id["t2b-venusa-fw-img"]["install"]["material_rel"], "VenusA/fw.img")
        self.assertEqual(by_id["t2b-venusa-fw-img"]["version"], "35.03.01.01.45.26.10.04.00.08")
        self.assertEqual(by_id["t2b-ws63-burntool-gold"]["kind"], "tool")
        self.assertEqual(payload["updated_by"], "NOAH-TEST")

    def test_missing_file_and_duplicate_id_are_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            image = root / "fw.img"
            image.write_bytes(b"x")
            with self.assertRaises(MaterialsError):
                build_manifest(root, [f"missing={root / 'nope.bin'}"], {}, root / "out.json")
            with self.assertRaises(MaterialsError):
                build_manifest(root, [f"same={image}", f"same={image}"], {}, root / "out.json")


if __name__ == "__main__":
    unittest.main()