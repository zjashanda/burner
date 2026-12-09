"""Pure marker parsing for CSK7 hex/img logs without hardware."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from core.phases import _marker_present  # noqa: E402


class Csk7Markers(unittest.TestCase):
    def test_hex_flash_success_variant(self):
        self.assertTrue(_marker_present("FLASH DOWNLOAD SUCCESS", "FLASH 0x0 SECTOR DOWNLOAD SUCCESS"))
        self.assertFalse(_marker_present("FLASH DOWNLOAD SUCCESS", "FLASH DOWNLOAD FAIL"))


if __name__ == "__main__":
    unittest.main()
