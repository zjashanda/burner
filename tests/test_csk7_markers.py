"""Pure marker parsing for CSK7 hex/img logs without hardware."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from core.phases import _marker_present, venusa_argv, venusa_burn_checks  # noqa: E402


class Chip:
    transport = {"burn_baud": 3000000, "burn_port": "COM22"}
    burn = {"tool_args": ["-l", "-m", "-d", "-s"], "image_addr": "0x0",
            "success_markers": ["CONNECT WITH ROM SUCCESS", "MD5 CHECK SUCCESS", "FLASH DOWNLOAD SUCCESS"]}


class Csk7Markers(unittest.TestCase):
    def test_hex_argv_has_no_address_and_keeps_required_flags(self):
        argv = venusa_argv("Uart_Burn_Tool.exe", Chip(), "fw.hex")
        self.assertEqual(argv[1:], ["-s", "-b", "3000000", "-p", "COM22", "-f", "fw.hex", "-l", "-m", "-d"])
        self.assertNotIn("-a", argv)
        self.assertNotIn("--address", argv)

    def test_img_argv_keeps_profile_address(self):
        argv = venusa_argv("Uart_Burn_Tool.exe", Chip(), "fw.img")
        self.assertEqual(argv[-2:], ["-a", "0x0"])
        output = "CONNECT WITH ROM SUCCESS\nMD5 CHECK SUCCESS\nFLASH DOWNLOAD SUCCESS"
        self.assertTrue(venusa_burn_checks(Chip.burn, "fw.img", output, 0)["ok"])

    def test_hex_flash_success_variant(self):
        self.assertTrue(_marker_present("FLASH DOWNLOAD SUCCESS", "FLASH 0x0 SECTOR DOWNLOAD SUCCESS"))
        self.assertFalse(_marker_present("FLASH DOWNLOAD SUCCESS", "FLASH DOWNLOAD FAIL"))

    def test_missing_any_required_marker_fails(self):
        full = "CONNECT WITH ROM SUCCESS\nMD5 CHECK SUCCESS\nFLASH DOWNLOAD SUCCESS"
        self.assertTrue(venusa_burn_checks(Chip.burn, "fw.hex", full, 0)["ok"])
        self.assertFalse(venusa_burn_checks(Chip.burn, "fw.hex", full.replace("MD5 CHECK SUCCESS\n", ""), 0)["ok"])

    def test_exit_zero_with_error_text_still_fails(self):
        output = "CONNECT WITH ROM SUCCESS\nMD5 CHECK SUCCESS\nFLASH DOWNLOAD SUCCESS\nHEX INPUT DOES NOT SUPPORT -a/--address"
        result = venusa_burn_checks(Chip.burn, "fw.hex", output, 0)
        self.assertFalse(result["ok"])
        self.assertFalse(result["checks"]["no_error_output"])


if __name__ == "__main__":
    unittest.main()
