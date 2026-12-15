"""verify.probe: active console probe for values that are not broadcast."""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from core import phases as phases_module  # noqa: E402
from core.profile import Profile, ProfileError  # noqa: E402

T2B = ROOT / "scripts" / "profiles" / "venusws63-pvm1003-t2b.json"
T2A = ROOT / "scripts" / "profiles" / "venusws63-pvm1003-t2a.json"


class FakeLogger:
    def __init__(self, port, baud, log_path):
        self.port = port
        self.baud = baud
        self.log_path = Path(log_path)
        self.stop_event = threading.Event()
        self.lines: list[str] = []
        self.writes: list[bytes] = []

    def start(self):
        return None

    def write(self, data: bytes) -> int:
        self.writes.append(data)
        return len(data)

    def snapshot(self):
        return {"port": self.port, "baud": self.baud, "log": str(self.log_path),
                "bytes": 0, "lines": 0, "error": "", "tail": []}


class ProbeProfileTests(unittest.TestCase):
    def test_t2b_and_t2a_declare_the_version_probe(self):
        for path in (T2B, T2A):
            with self.subTest(profile=path.name):
                profile = Profile(path)
                probe = profile.chip("venusa").verify["probe"]
                self.assertEqual(probe["command"], "version")
                self.assertEqual(probe["line_ending"], "crlf")
                self.assertEqual(probe["delay_s"], 8.0)
                self.assertEqual(probe["attempts"], 2)
                self.assertEqual(probe["retry_delay_s"], 2.0)
                self.assertNotIn("probe", profile.chip("hisi").verify)

    def test_invalid_probe_is_rejected(self):
        raw = json.loads(T2B.read_text(encoding="utf-8"))
        base = raw["chips"][0]["verify"]["probe"]
        cases = {
            "missing-command": {"line_ending": "crlf"},
            "unknown-key": {**base, "extra": True},
            "too-many-attempts": {**base, "attempts": 6},
            "delay-not-smaller-than-window": {**base, "delay_s": 45},
        }
        with tempfile.TemporaryDirectory() as tmp:
            for name, probe in cases.items():
                with self.subTest(case=name):
                    broken = json.loads(json.dumps(raw))
                    broken["chips"][0]["verify"]["probe"] = probe
                    path = Path(tmp) / f"{name}.json"
                    path.write_text(json.dumps(broken), encoding="utf-8")
                    with self.assertRaises(ProfileError):
                        Profile(path)


class CaptureProbeTests(unittest.TestCase):
    def test_probe_reuses_the_logger_and_records_evidence(self):
        chip = SimpleNamespace(id="venusa", log_port="COM5", log_baud=921600)
        ctx = {"profile": SimpleNamespace(chips=[chip]), "run_dir": Path(tempfile.gettempdir()),
               "audit": object()}
        loggers: list[FakeLogger] = []

        def factory(port, baud, log_path):
            logger = FakeLogger(port, baud, log_path)
            loggers.append(logger)
            return logger

        with mock.patch.object(phases_module, "PortLogger", side_effect=factory), \
                mock.patch.object(phases_module, "open_control", return_value=mock.MagicMock()), \
                mock.patch.object(phases_module, "power_cycle", return_value={"verdict": "PASS"}), \
                mock.patch.object(phases_module.time, "sleep", return_value=None):
            result = phases_module._capture_window(
                ctx, "verify:venusa", 0.2,
                probe={"command": "version", "line_ending": "crlf", "delay_s": 0.0,
                       "attempts": 2, "retry_delay_s": 0.0},
                probe_chip="venusa",
            )

        self.assertEqual(loggers[0].writes, [b"version\r\n", b"version\r\n"])
        self.assertEqual(result["probe"]["command"], "version")
        self.assertEqual(result["probe"]["port"], "COM5")
        self.assertEqual(len(result["probe"]["attempts"]), 2)

    def test_no_probe_keeps_the_old_passive_behavior(self):
        chip = SimpleNamespace(id="venusa", log_port="COM5", log_baud=921600)
        ctx = {"profile": SimpleNamespace(chips=[chip]), "run_dir": Path(tempfile.gettempdir()),
               "audit": object()}
        loggers: list[FakeLogger] = []

        def factory(port, baud, log_path):
            logger = FakeLogger(port, baud, log_path)
            loggers.append(logger)
            return logger

        with mock.patch.object(phases_module, "PortLogger", side_effect=factory), \
                mock.patch.object(phases_module, "open_control", return_value=mock.MagicMock()), \
                mock.patch.object(phases_module, "power_cycle", return_value={"verdict": "PASS"}), \
                mock.patch.object(phases_module.time, "sleep", return_value=None):
            result = phases_module._capture_window(ctx, "verify:venusa", 0.2)

        self.assertEqual(loggers[0].writes, [])
        self.assertNotIn("probe", result)


if __name__ == "__main__":
    unittest.main()
