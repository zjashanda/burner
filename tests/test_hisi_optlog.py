"""Pure HiSi optLog evidence grading; does not invoke tools or hardware."""
import hashlib
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from core.contract import decode_text_candidates  # noqa: E402
from core.phases import hisi_optlog_checks  # noqa: E402


PARTS = ["root_loaderboot_sign.bin", "root_params_sign.bin", "ssb_sign.bin",
         "flashboot_sign.bin", "flashboot_backup_sign.bin", "ws63_all_nv.bin",
         "ws63-liteos-app-sign.bin", "efuse_cfg.bin"]
NINTH = "ws63-liteos-mfg-sign.bin"


class HisiOptlogTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "optLog.txt").write_bytes(b"")

    def tearDown(self):
        self.tmp.cleanup()

    def grade(self, raw, parts=PARTS, min_count=8, tool_log="BurnTool reports 8/8 bins programmed"):
        return hisi_optlog_checks(raw, ["烧写完成成功"], ["烧写失败"], parts,
                                  min_count, tool_log)

    def test_gb18030_chinese_success_marker_is_decoded(self):
        raw = "分区烧写完成成功 " + " ".join(PARTS)
        raw = raw.encode("gb18030")
        result = self.grade(raw)
        self.assertEqual(result["encoding"], "gb18030")
        self.assertTrue(result["checks"]["success_markers_or_signed_parts"])
        self.assertTrue(result["checks"]["partition_markers_complete"])
        self.assertTrue(result["ok"])

    def test_corrupt_optlog_falls_back_only_with_explicit_8_of_8_and_clean_tool_log(self):
        raw = b"????????????"
        result = self.grade(raw, tool_log="BurnTool 8/8 bins programmed")
        self.assertTrue(result["ok"])
        self.assertTrue(result["summarized_partition_count"])
        noisy = self.grade(raw, tool_log="ERROR: write failed")
        self.assertFalse(noisy["ok"])

    def test_missing_partition_marker_or_count_fails(self):
        raw = "分区烧写完成成功 " + " ".join(PARTS[:-1])
        self.assertFalse(self.grade(raw.encode("gb18030"), tool_log="tool complete")["ok"])
        self.assertFalse(self.grade(b"????", tool_log="7/8 bins programmed")["ok"])

    def test_ninth_partition_is_not_silently_required_for_midea_eight_part_baseline(self):
        raw = "分区烧写完成成功 " + " ".join(PARTS)
        result = self.grade(raw.encode("gb18030"))
        self.assertTrue(result["ok"])
        self.assertNotIn(NINTH, result["expected_parts"])

    def test_raw_bytes_digest_survives_decode_and_3_9_style_api(self):
        raw = "烧写完成成功".encode("gb18030")
        candidates = decode_text_candidates(raw)
        self.assertTrue(any("烧写完成成功" in text for _, text in candidates))
        result = self.grade(raw)
        self.assertEqual(result["raw_sha256"], hashlib.sha256(raw).hexdigest())

    def test_python_38_fails_fast_with_documented_minimum(self):
        from burn import main
        with mock.patch("burn.sys.version_info", (3, 8, 20)):
            self.assertEqual(main(["plan", "--profile", str(self.root / "missing.json"),
                                   "--run-dir", str(self.root / "run")]), 2)


if __name__ == "__main__":
    unittest.main()
