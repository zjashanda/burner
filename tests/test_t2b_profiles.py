"""T2B/T2A burn profile, cleanup, HISI grading and argv tests. No hardware."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from core import phases as phases_module  # noqa: E402
from core.profile import Profile  # noqa: E402
from core.state import plan_steps  # noqa: E402

T2B = ROOT / "scripts" / "profiles" / "venusws63-pvm1003-t2b.json"
T2A = ROOT / "scripts" / "profiles" / "venusws63-pvm1003-t2a.json"
PARTS = [
    "root_loaderboot_sign.bin", "root_params_sign.bin", "ssb_sign.bin",
    "flashboot_sign.bin", "flashboot_backup_sign.bin", "ws63-liteos-app-sign.bin",
    "efuse_cfg.bin", "ws63-liteos-mfg-sign.bin",
]


class ProfileTests(unittest.TestCase):
    def test_t2b_plan_is_venusa_first_and_cleans_hisi_before_burn(self):
        profile = Profile(T2B)
        self.assertEqual(profile.family, "midea")
        self.assertEqual(profile.control["commands"]["power_cut"], "uut-switch1.off")
        self.assertEqual(profile.control["commands"]["power_restore"], "uut-switch1.on")
        self.assertEqual([chip.id for chip in profile.chips], ["venusa", "hisi"])
        self.assertEqual(plan_steps(profile), [
            "preflight", "boot:venusa", "burn:venusa", "verify:venusa",
            "cleanup:hisi", "burn:hisi", "recover:hisi", "verify:hisi", "receipt",
        ])
        hisi = profile.chip("hisi")
        self.assertTrue(hisi.cleanup_required)
        self.assertEqual(hisi.cleanup["commands"], [
            "at+listen=listen flash clear 0x6013",
            "at+listen=listen flash clear 0x6014",
        ])
        self.assertEqual(hisi.cleanup["post_commands"], ["at+listen=listen flash show"])
        self.assertEqual(hisi.verify["mode"], "boot")
        self.assertEqual(hisi.recover["pre"], "power-cycle")
        self.assertEqual(hisi.recover["post"], "power-cycle")
        self.assertEqual(hisi.recover["wait_before_command_s"], 5.0)
        self.assertEqual(hisi.recover["attempts"], 5)

    def test_t2a_plan_is_hisi_first(self):
        """T2A 的 2.9.18 实测顺序：WS63(HISI) 先烧，VenusA(CSK7) 后烧。"""
        profile = Profile(T2A)
        self.assertEqual([chip.id for chip in profile.chips], ["hisi", "venusa"])
        self.assertEqual(plan_steps(profile), [
            "preflight",
            "cleanup:hisi", "burn:hisi", "recover:hisi", "verify:hisi",
            "boot:venusa", "burn:venusa", "verify:venusa",
            "receipt",
        ])

    def test_t2a_keeps_cleanup_probe_and_recover(self):
        """顺序调整不得丢掉 verify.probe、cleanup:hisi 或 recover:hisi。"""
        profile = Profile(T2A)
        hisi = profile.chip("hisi")
        venusa = profile.chip("venusa")
        self.assertTrue(hisi.cleanup_required)
        self.assertEqual(hisi.cleanup["commands"], [
            "at+listen=listen flash clear 0x6013",
            "at+listen=listen flash clear 0x6014",
        ])
        self.assertTrue(hisi.recover_required)
        self.assertTrue(hisi.recover_before_verify)
        self.assertEqual(hisi.recover["command"], "AT+FTM=0")
        self.assertEqual(hisi.verify["mode"], "boot")
        self.assertEqual(venusa.verify["probe"]["command"], "version")
        self.assertTrue(venusa.boot_required)

    def test_chip_order_is_profile_data_not_state_machine_logic(self):
        """同一份 chip 数据换顺序，plan 必须跟着换：状态机里没有项目分支。"""
        raw = json.loads(T2A.read_text(encoding="utf-8"))
        self.assertEqual([chip["id"] for chip in raw["chips"]], ["hisi", "venusa"])
        raw["chips"] = list(reversed(raw["chips"]))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "reversed.json"
            path.write_text(json.dumps(raw), encoding="utf-8")
            reversed_plan = plan_steps(Profile(path))
        self.assertEqual(reversed_plan, [
            "preflight",
            "boot:venusa", "burn:venusa", "verify:venusa",
            "cleanup:hisi", "burn:hisi", "recover:hisi", "verify:hisi",
            "receipt",
        ])
        source = (ROOT / "scripts" / "core" / "state.py").read_text(encoding="utf-8")
        self.assertNotIn("t2a", source.lower())
        self.assertNotIn("t2b", source.lower())

    def test_t2a_ports_are_isolated(self):
        profile = Profile(T2A)
        self.assertEqual(profile.control["port"], "COM23")
        self.assertEqual(profile.chip("venusa").transport["log_port"], "COM22")
        self.assertEqual(profile.chip("hisi").transport["log_port"], "COM21")
        self.assertEqual(profile.chip("hisi").transport["burn_port"], "COM21")
        self.assertEqual(profile.chip("hisi").burn["image"], "t2a-ws63-fwpkg")

    def test_both_profiles_keep_the_same_burn_contract(self):
        for path in (T2B, T2A):
            with self.subTest(profile=path.name):
                raw = json.loads(path.read_text(encoding="utf-8"))
                hisi = next(chip for chip in raw["chips"] if chip["id"] == "hisi")
                self.assertEqual(hisi["burn"]["onlyburn_parts"], PARTS)
                self.assertTrue(hisi["burn"]["grade_last_result"])
                self.assertTrue(hisi["burn"]["require_parts"])
                self.assertTrue(hisi["burn"]["allow_structural_success"])
                self.assertEqual(hisi["burn"]["kick_delay_s"], 0.8)
                self.assertEqual(hisi["burn"]["cut_to_restore_s"], 2.0)
                self.assertEqual(hisi["recover"]["command"], "AT+FTM=0")


class ArgvTests(unittest.TestCase):
    def test_img_keeps_address_and_hex_drops_it(self):
        profile = Profile(T2B)
        chip = profile.chip("venusa")
        with tempfile.TemporaryDirectory() as tmp:
            img = Path(tmp) / "fw.img"
            img.write_bytes(b"img")
            argv_img = phases_module.venusa_argv(Path("Uart_Burn_Tool.exe"), chip, img)
            hex_file = Path(tmp) / "fw.hex"
            hex_file.write_bytes(b"hex")
            argv_hex = phases_module.venusa_argv(Path("Uart_Burn_Tool.exe"), chip, hex_file)
        self.assertIn("-a", argv_img)
        self.assertEqual(argv_img[-2:], ["-a", "0x0"])
        self.assertNotIn("-a", argv_hex)
        self.assertEqual(argv_img[:2], ["Uart_Burn_Tool.exe", "-s"])
        self.assertIn("3000000", argv_img)
        self.assertIn("COM5", argv_img)


class HisiGradingTests(unittest.TestCase):
    def burn(self):
        return {"onlyburn_parts": PARTS, "success_tokens": ["成功"], "failure_tokens": ["失败"],
                "grade_last_result": True, "require_parts": True, "allow_structural_success": True}

    def log(self, result: str = "成功", parts=None) -> str:
        names = PARTS if parts is None else parts
        body = ["烧写bin文件"]
        body += [f"{index}. {name}" for index, name in enumerate(names, 1)]
        body += [f"烧写结果：{result}"]
        return "\n".join(body)

    def garbled_log(self, result: str = "????:??", parts=None) -> str:
        names = PARTS if parts is None else parts
        body = ["??bin??:"]
        body += [f"{index}.{name}" for index, name in enumerate(names)]
        body += ["COM?:COM3", result]
        return "\n".join(body)

    def test_last_result_wins_over_an_earlier_failure(self):
        text = "烧写结果：失败\n" + "烧写bin文件\n" + "\n".join(
            f"{index}. {name}" for index, name in enumerate(PARTS, 1)
        ) + "\n烧写结果：成功\n"
        graded = phases_module.hisi_burn_checks(self.burn(), text, 0, True)
        self.assertTrue(graded["ok"])
        self.assertEqual(graded["last_result"], "成功")
        self.assertEqual(graded["attempts"], 2)
        self.assertEqual(graded["parts"], PARTS)

    def test_missing_partition_fails(self):
        graded = phases_module.hisi_burn_checks(self.burn(), self.log(parts=PARTS[:-1]), 0, True)
        self.assertFalse(graded["ok"])
        self.assertFalse(graded["checks"]["onlyburn_parts"])

    def test_garbled_result_can_only_pass_with_structural_evidence(self):
        garbled = "烧写bin文件\n" + "\n".join(
            f"{index}. {name}" for index, name in enumerate(PARTS, 1)
        ) + "\n"
        graded = phases_module.hisi_burn_checks(self.burn(), garbled, 0, True)
        self.assertTrue(graded["ok"])
        self.assertTrue(graded["structural_success"])
        self.assertIsNone(graded["last_result"])
        failed = phases_module.hisi_burn_checks(self.burn(), garbled, 1, True)
        self.assertFalse(failed["ok"])

    def test_garbled_header_with_all_parts_passes_on_exit_zero(self):
        graded = phases_module.hisi_burn_checks(self.burn(), self.garbled_log(), 0, True)
        self.assertTrue(graded["ok"])
        self.assertTrue(graded["structural_success"])
        self.assertEqual(graded["parts"], PARTS)
        self.assertIsNone(graded["last_result"])

    def test_garbled_header_with_exit_five_stays_failed(self):
        graded = phases_module.hisi_burn_checks(
            self.burn(), self.garbled_log("????:??,5"), 5, True
        )
        self.assertFalse(graded["ok"])
        self.assertFalse(graded["structural_success"])
        self.assertEqual(graded["parts"], PARTS)
        self.assertFalse(graded["checks"]["success_tokens"])

    def test_garbled_header_with_missing_partition_fails(self):
        graded = phases_module.hisi_burn_checks(
            self.burn(), self.garbled_log(parts=PARTS[:-1]), 0, True
        )
        self.assertFalse(graded["ok"])
        self.assertEqual(len(graded["parts"]), len(PARTS) - 1)

    def test_last_garbled_block_wins(self):
        text = "\n".join([
            "??bin??:", "0.old", "1.old2", "COM?:COM3", "????:??",
            "??bin??:", "0.new", "1.new2", "COM?:COM3", "????:??",
        ])
        self.assertEqual(phases_module.optlog_parts(text), ["new", "new2"])

    def test_structural_fallback_is_profile_opt_in(self):
        burn = self.burn()
        burn["allow_structural_success"] = False
        garbled = "烧写bin文件\n" + "\n".join(
            f"{index}. {name}" for index, name in enumerate(PARTS, 1)
        ) + "\n"
        graded = phases_module.hisi_burn_checks(burn, garbled, 0, True)
        self.assertFalse(graded["ok"])

    def test_structural_fallback_accepts_an_explicit_tool_stop(self):
        garbled = "烧写bin文件\n" + "\n".join(
            f"{index}. {name}" for index, name in enumerate(PARTS, 1)
        ) + "\n"
        stopped = phases_module.hisi_burn_checks(
            self.burn(), garbled, None, True, tool_terminated=True
        )
        self.assertTrue(stopped["ok"])
        self.assertTrue(stopped["structural_success"])
        not_stopped = phases_module.hisi_burn_checks(
            self.burn(), garbled, None, True, tool_terminated=False
        )
        self.assertFalse(not_stopped["ok"])


class CleanupTests(unittest.TestCase):
    class Handle:
        def __init__(self):
            self.writes = []
            self.closed = False

        def reset_input_buffer(self):
            pass

        def write(self, data):
            self.writes.append(data)

        def flush(self):
            pass

        def read(self, size):
            return b"OK\r\n" if len(self.writes) == 1 else b""

        def close(self):
            self.closed = True

    class SerialModule:
        handle = None

        @classmethod
        def Serial(cls, *args, **kwargs):
            cls.handle = CleanupTests.Handle()
            return cls.handle

    def test_cleanup_writes_pre_burn_commands_and_raw_log(self):
        profile = Profile(T2B)
        chip = profile.chip("hisi")
        chip.cleanup = dict(chip.cleanup, read_s=0.0, command_gap_s=0.0, pre_wait_s=0.0)
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(phases_module, "serial_module", lambda: CleanupTests.SerialModule):
                receipt = phases_module.phase_cleanup({"run_dir": tmp, "profile": profile}, chip)
            raw = Path(receipt["raw_log"]).read_bytes()
        self.assertEqual(receipt["verdict"], "PASS")
        self.assertTrue(receipt["checks"]["commands_sent"])
        self.assertIn(b"at+listen=listen flash clear 0x6013", raw)
        self.assertIn(b"at+listen=listen flash clear 0x6014", raw)
        self.assertIn(b"at+listen=listen flash show", raw)
        self.assertEqual(len(CleanupTests.SerialModule.handle.writes), 3)


class HisiTimingTests(unittest.TestCase):
    def test_default_timing_matches_the_old_auto_burn_flow(self):
        self.assertEqual(phases_module.hisi_power_timing({}), (0.8, 2.0))

    def test_profile_timing_is_used(self):
        self.assertEqual(
            phases_module.hisi_power_timing({"kick_delay_s": 0.5, "cut_to_restore_s": 1.5}),
            (0.5, 1.5),
        )

    def test_negative_timing_is_refused(self):
        with self.assertRaises(phases_module.BenchError):
            phases_module.hisi_power_timing({"kick_delay_s": -1})


if __name__ == "__main__":
    unittest.main()
