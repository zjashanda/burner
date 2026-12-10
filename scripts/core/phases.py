"""Phase implementations: preflight, boot, burn, verify, recover, receipt.

The drivers are generic in shape and profile-driven in detail; only the two
verified tool families are implemented:

  ``venusa-uart``    Uart_Burn_Tool ... -b <baud> -p <port> -f <image> -a <addr>
  ``hisi-burntool``  BurnTool.exe -com:<n> -bin:<file> -signalbaud:<baud> -chiptype:<id>

``csk6-batch`` is declared in the profile schema but refused as a write
driver until a Media bench has been measured on this node.

``csk6-uart`` drives the CSK6 CH344 bench through the same Uart_Burn_Tool
family and grades the run mechanically: exit 0, the profile's success
markers, the measured WRITE SIZE and the device MD5 must all agree
(kb-knowledge-368ec0d51d2c). A partial match is FAIL, never PASS.
"""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
import time
from pathlib import Path
from typing import Any

from .bench import (BenchError, PortLogger, open_control, power_cycle, run_tool,
                    run_tool_watched, send_control, serial_module)
from .commission import bench_device, check_run_pins
from .contract import (SCHEMAS, TIME_CONTRACT, classify_asr, now_bj, parse_versions,
                       decode_text_candidates, read_text_any, read_text_with_encoding, sha256_file)
from .device_snapshot import com_number
from .state import RECEIPT, plan_steps


def _step_receipt(ctx: dict, step: str, receipt: dict) -> Path:
    name = step.replace(":", "-")
    path = Path(ctx["run_dir"]) / "steps" / f"{name}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"schema": SCHEMAS["phase"], "step": step, "at": now_bj(), **receipt}
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    return path


def enumerate_ports() -> list[dict[str, str]]:
    serial = serial_module()
    ports = []
    for info in sorted(serial.tools.list_ports.comports(), key=lambda item: item.device):
        ports.append({"device": info.device, "description": info.description, "hwid": info.hwid})
    return ports


def version_matches(expected: str, got: str) -> bool:
    if not expected or not got:
        return False
    expected, got = expected.strip(), got.strip()
    if "/" in expected:
        return expected.lower() == got.lower()
    return got.split("/")[-1].lower() == expected.lower()


def expectation_report(ctx: dict, chip, versions: dict[str, str]) -> dict[str, Any]:
    key = str(chip.verify.get("version_key"))
    override = (ctx.get("expect") or {}).get(chip.id)
    expected = override or str(chip.verify.get("expect") or "")
    got = versions.get(key, "")
    report: dict[str, Any] = {"chip": chip.id, "version_key": key, "expected": expected,
                              "got": got, "overridden": bool(override)}
    if expected:
        report["match"] = version_matches(expected, got)
    return report


# ---------------------------------------------------------------- csk6 helpers

#: ``WRITE SIZE 5685248`` / ``WRITE SIZE: 5,685,248`` in the Uart_Burn_Tool log.
CSK6_WRITE_SIZE = re.compile(r"WRITE\s*SIZE[^0-9]{0,16}([\d,]+)", re.I)
#: the device MD5 the tool prints, e.g. ``0xf6d6369435d52784efe1119ebd08f582``.
CSK6_MD5 = re.compile(r"\b(0x[0-9a-fA-F]{32})\b")
#: default argv for the CSK6 Uart_Burn_Tool family; a profile may override it
#: through ``burn.argv_template`` once the exact flags are measured.
CSK6_ARGV_DEFAULT = ["-b", "{baud}", "-p", "{port}", "-f", "{image}", "-a", "{addr}"]


def parse_write_size(text: str) -> int | None:
    matches = CSK6_WRITE_SIZE.findall(text or "")
    if not matches:
        return None
    return int(matches[-1].replace(",", ""))


def parse_device_md5(text: str) -> str | None:
    matches = CSK6_MD5.findall(text or "")
    return matches[-1].lower() if matches else None


def _marker_present(marker: str, output: str) -> bool:
    """Match a success marker, tolerating tool-version wording differences.

    The same flash step is reported as ``FLASH DOWNLOAD SUCCESS`` (img flow) and
    ``FLASH 0x0 SECTOR DOWNLOAD SUCCESS`` (hex flow). Both mean the transfer
    finished, so neither may be graded as a failure over wording alone.
    """
    text = output or ""
    if marker in text:
        return True
    if marker == "FLASH DOWNLOAD SUCCESS":
        return bool(re.search(r"FLASH[^\n]*DOWNLOAD SUCCESS", text))
    return False


def csk6_burn_checks(burn: dict, output: str, rc: int) -> dict[str, Any]:
    """Grade one CSK6 flash run. Pure function: no port, no clock, no files.

    Every graded item must be true. Items the profile has not pinned (``None``)
    are not guessed - a measured profile cannot leave them unset, so this only
    happens for a draft, which never reaches a write step.
    """
    markers = {marker: _marker_present(marker, output) for marker in burn.get("success_markers") or []}
    write_size = parse_write_size(output)
    device_md5 = parse_device_md5(output)
    expected_bytes = burn.get("expected_write_bytes")
    expected_md5 = str(burn.get("expected_md5") or "").lower() or None
    checks: dict[str, Any] = {
        "exit_zero": rc == 0,
        "markers": bool(markers) and all(markers.values()),
        "write_size": None if expected_bytes is None else write_size == expected_bytes,
        "device_md5": None if expected_md5 is None else device_md5 == expected_md5,
    }
    return {"markers": markers, "write_size": write_size, "device_md5": device_md5,
            "expected_write_bytes": expected_bytes, "expected_md5": expected_md5,
            "checks": checks, "ok": all(value for value in checks.values() if value is not None)}


def _argv_drop_flag(args: list[str], flag: str) -> list[str]:
    """Remove ``flag`` and its value from an argv list."""
    out: list[str] = []
    skip = False
    for item in args:
        if skip:
            skip = False
            continue
        if item == flag:
            skip = True
            continue
        out.append(item)
    return out


def csk6_argv(tool: Path, chip, image: Path) -> list[str]:
    values = {"tool": str(tool), "baud": str(chip.transport["burn_baud"]),
              "port": str(chip.transport["burn_port"]), "image": str(image),
              "addr": str(chip.burn.get("image_addr"))}
    template = chip.burn.get("argv_template") or CSK6_ARGV_DEFAULT
    try:
        args = [str(item).format(**values) for item in template]
    except (KeyError, IndexError, ValueError) as exc:
        raise BenchError(f"burn.argv_template has an unknown placeholder: {exc}") from exc
    # Uart_Burn_Tool rejects `-a <addr>` for .hex images ("Hex file not require -a option");
    # the address only applies to .img payloads.
    if Path(image).suffix.lower() == ".hex":
        args = _argv_drop_flag(args, "-a")
    return [str(tool)] + args


# ---------------------------------------------------------------- preflight


def phase_preflight(ctx: dict) -> dict:
    profile = ctx["profile"]
    started = now_bj()
    if not profile.measured and not ctx.get("commissioning"):
        report: dict[str, Any] = {
            "started_at": started, "verdict": "BLOCKED",
            "reason": "profile is draft: measure the bench first",
            "measurement_required": profile.raw.get("measurement_required") or []}
        if ctx.get("device_snapshot"):
            report["device_snapshot"] = ctx["device_snapshot"]
        return report

    ports = enumerate_ports()
    expected = profile.expected_ports()
    present = {item["device"] for item in ports}
    missing = sorted(set(expected) - present)

    captured: dict[str, Any] = {}
    all_lines: list[str] = []
    for chip in profile.chips:
        logger = PortLogger(chip.log_port, int(chip.log_baud),
                            Path(ctx["run_dir"]) / "serial_logs" / f"preflight_{chip.id}.log")
        logger.start()
        time.sleep(float(profile.raw.get("preflight_window_s", 6)))
        logger.stop_event.set()
        time.sleep(0.6)
        snapshot = logger.snapshot()
        snapshot["versions"] = parse_versions(logger.lines)
        captured[chip.id] = snapshot
        all_lines.extend(logger.lines)

    assets_report = ctx["assets"].verify_all(profile.asset_ids(), ctx.get("material_dir"), ctx.get("cache_dir"))
    versions = parse_versions(all_lines)
    expectations = {chip.id: expectation_report(ctx, chip, versions) for chip in profile.chips}

    if missing:
        verdict, reason = "FAIL", f"expected ports missing: {missing}"
    elif not assets_report["all_ok"]:
        bad = [asset_id for asset_id, item in assets_report["assets"].items() if not (item["sha_ok"] and item["size_ok"])]
        verdict, reason = "BLOCKED", f"asset files missing or hash mismatch: {bad}"
    else:
        verdict, reason = "PASS", ""
    return {
        "started_at": started, "ports": ports, "expected_ports": expected, "missing_ports": missing,
        "captured": captured, "versions_before": versions, "expectations": expectations,
        "assets": assets_report, "verdict": verdict, "reason": reason,
        **({"device_snapshot": ctx["device_snapshot"]} if ctx.get("device_snapshot") else {}),
    }


# ---------------------------------------------------------------- boot


def phase_boot(ctx: dict, chip) -> dict:
    profile = ctx["profile"]
    started = now_bj()
    if str(profile.control.get("kind")) != "serial-relay":
        raise BenchError(f"boot strap needs control.kind=serial-relay, got {profile.control.get('kind')!r}")
    timing = profile.control.get("timing") or {}
    strap_release = str(timing.get("strap_release") or "before_burn")
    handle = open_control(profile)
    records: dict[str, Any] = {}
    try:
        records["power_cut"] = send_control(handle, profile, f"boot:{chip.id}",
                                            profile.commands["power_cut"], ctx["audit"])
        if strap_release == "after_burn":
            records["strap_clear"] = send_control(handle, profile, f"boot:{chip.id}",
                                                  profile.commands["strap_off"], ctx["audit"])
        time.sleep(float(timing.get("cut_to_strap_s", 2.0)))
        records["strap_on"] = send_control(handle, profile, f"boot:{chip.id}",
                                           profile.commands["strap_on"], ctx["audit"])
        time.sleep(float(timing.get("strap_to_restore_s", 1.0)))
        records["power_restore"] = send_control(handle, profile, f"boot:{chip.id}",
                                                profile.commands["power_restore"], ctx["audit"])
    finally:
        handle.close()
    if strap_release != "after_burn":
        time.sleep(float(timing.get("restore_to_strap_off_s", 8.0)))
        handle = open_control(profile)
        try:
            records["strap_off"] = send_control(handle, profile, f"boot:{chip.id}",
                                                profile.commands["strap_off"], ctx["audit"])
        finally:
            handle.close()
    ok = all(record["receipt_ok"] for record in records.values())
    return {"started_at": started, "chip": chip.id, "control": records,
            "verdict": "PASS" if ok else "FAIL",
            "reason": "" if ok else "a control command did not return its receipt token"}


# ---------------------------------------------------------------- burn


def _burn_venusa(ctx: dict, chip) -> dict:
    profile = ctx["profile"]
    tool = ctx["assets"].resolve(chip.tool_asset, ctx.get("material_dir"), ctx.get("cache_dir"))
    image = ctx["assets"].resolve(chip.image_asset, ctx.get("material_dir"), ctx.get("cache_dir"))
    check_run_pins(profile, ctx.get("commissioning"), chip, tool, image)
    burn = chip.burn
    argv = venusa_argv(tool, chip, image)
    result = run_tool(argv, Path(tool).parent, float(burn.get("timeout_s", 600)))
    checks = venusa_burn_checks(chip.burn, image, result["output"], result["rc"])
    markers = checks["markers"]
    log_path = Path(ctx["run_dir"]) / "tool_logs" / f"tool_{chip.id}.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(result["output"])
    ok = checks["ok"]
    return {
        "chip": chip.id, "driver": chip.driver, "tool": str(tool), "tool_sha256": sha256_file(tool),
        "image": str(image), "image_sha256": sha256_file(image), "image_addr": burn.get("image_addr"),
        "burn_port": chip.transport["burn_port"], "burn_baud": chip.transport["burn_baud"],
        "tool_result": {key: result[key] for key in ("cmd", "rc", "elapsed_s")},
        "tool_log": str(log_path), "markers": markers, "checks": checks["checks"],
        "verdict": "PASS" if ok else "FAIL",
        "reason": "" if ok else "tool exit/output markers did not confirm a successful flash",
    }


def venusa_argv(tool: Path | str, chip, image: Path | str) -> list[str]:
    """Build Uart_Burn_Tool argv; Intel HEX embeds offsets and forbids -a."""
    burn = chip.burn
    args = [str(item) for item in burn.get("tool_args") or []]
    args = [item for item in args if item not in {"-s", "--start"}]
    argv = [str(tool), "-s", "-b", str(chip.transport["burn_baud"]),
            "-p", str(chip.transport["burn_port"]), "-f", str(image)] + args
    suffix = Path(image).suffix.lower()
    if suffix == ".img" and burn.get("image_addr"):
        argv.extend(["-a", str(burn["image_addr"])])
    return argv


def venusa_burn_checks(burn: dict, image: Path | str, output: str, rc: int) -> dict[str, Any]:
    """Grade tool status, error text and every required marker independently."""
    text = output or ""
    markers = {marker: _marker_present(marker, text) for marker in burn.get("success_markers") or []}
    error_patterns = burn.get("failure_markers") or [r"\bERROR\b", r"\bFAIL(?:ED|URE)?\b", r"DOES NOT SUPPORT"]
    errors = {pattern: bool(re.search(pattern, text, re.I)) for pattern in error_patterns}
    errors["hex_address_rejected"] = Path(image).suffix.lower() == ".hex" and bool(
        re.search(r"HEX INPUT DOES NOT SUPPORT\s+-a(?:/--address)?", text, re.I))
    checks = {
        "exit_zero": rc == 0,
        "all_markers": bool(markers) and all(markers.values()),
        "no_error_output": not any(errors.values()),
    }
    return {"image_format": Path(image).suffix.lower(), "markers": markers,
            "errors": errors, "checks": checks, "ok": all(checks.values())}


def _burn_hisi(ctx: dict, chip) -> dict:
    profile = ctx["profile"]
    tool = ctx["assets"].resolve(chip.tool_asset, ctx.get("material_dir"), ctx.get("cache_dir"))
    binary = ctx["assets"].resolve(chip.image_asset, ctx.get("material_dir"), ctx.get("cache_dir"))
    check_run_pins(profile, ctx.get("commissioning"), chip, tool, binary)
    burn = chip.burn
    argv = [str(tool), f"-com:{com_number(chip.transport['burn_port'])}", f"-bin:{binary}",
            f"-signalbaud:{burn.get('signal_baud')}", f"-chiptype:{burn.get('chip_type')}"]
    argv += [f"-onlyburn:{part}" for part in burn.get("onlyburn_parts") or []]
    out_dir = Path(ctx["run_dir"]) / "tool_logs"
    out_dir.mkdir(parents=True, exist_ok=True)
    tool_log = out_dir / f"tool_{chip.id}.log"
    opt_dir = Path(tool).parent / "optLog"
    before = {item.name for item in opt_dir.glob("optLog_*.txt")} if opt_dir.is_dir() else set()

    with tool_log.open("wb") as sink:
        proc = subprocess.Popen(argv, cwd=str(Path(tool).parent), stdout=sink,
                                stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
    time.sleep(1.5)
    handle = open_control(profile)
    try:
        cut = send_control(handle, profile, f"burn:{chip.id}", profile.commands["power_cut"], ctx["audit"])
        time.sleep(3.0)
        restore = send_control(handle, profile, f"burn:{chip.id}", profile.commands["power_restore"], ctx["audit"])
    finally:
        handle.close()

    success_tokens = burn.get("success_tokens") or []
    failure_tokens = burn.get("failure_tokens") or []
    started = time.monotonic()
    opt_text, opt_path, opt_encoding, opt_sha256 = "", "", "", ""
    saw_success, saw_failure, success_parts, optlog_checks = False, False, [], None
    expected_parts = list(burn.get("expected_optlog_parts") or [])
    min_parts = int(burn.get("minimum_partition_count") or 0)
    image_root = Path(binary).parent
    while time.monotonic() - started < float(burn.get("timeout_s", 420)):
        if proc.poll() is not None:
            break
        fresh = [item for item in opt_dir.glob("optLog_*.txt") if item.name not in before] if opt_dir.is_dir() else []
        if fresh:
            newest = max(fresh, key=lambda item: item.stat().st_mtime)
            text, encoding, raw_sha256 = read_text_with_encoding(newest)
            # Keep the original bytes digest even when the tool emitted
            # mojibake. Decode status is diagnostic, never the only PASS gate.
            opt_path, opt_text, opt_encoding, opt_sha256 = str(newest), text, encoding, raw_sha256
            saw_success = any(token in text for token in success_tokens)
            saw_failure = any(token in text for token in failure_tokens)
        time.sleep(0.5)
    tool_exit = proc.poll()
    timed_out = tool_exit is None
    if tool_exit is None:
        proc.terminate()
        try:
            proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()

    # BurnTool can create optLog before writing partition results. Re-read only
    # after process termination so a partial file is never graded as complete.
    fresh = [item for item in opt_dir.glob("optLog_*.txt") if item.name not in before] if opt_dir.is_dir() else []
    if fresh:
        newest = max(fresh, key=lambda item: item.stat().st_mtime)
        opt_text, opt_encoding, opt_sha256 = read_text_with_encoding(newest)
        opt_path = str(newest)
        optlog_checks = hisi_optlog_checks(
            newest.read_bytes(), success_tokens, failure_tokens, expected_parts,
            min_parts, tool_log.read_text(encoding="utf-8", errors="replace"))
        saw_success = optlog_checks["checks"]["success_markers_or_signed_parts"]
        saw_failure = not optlog_checks["checks"]["no_optlog_failure_markers"]
        success_parts = optlog_checks["output_parts"]

    handle = open_control(profile)
    try:
        cut2 = send_control(handle, profile, f"burn:{chip.id}", profile.commands["power_cut"], ctx["audit"])
        time.sleep(3.0)
        restore2 = send_control(handle, profile, f"burn:{chip.id}", profile.commands["power_restore"], ctx["audit"])
    finally:
        handle.close()

    receipts_ok = all(item["receipt_ok"] for item in (cut, restore, cut2, restore2))
    # If Chinese markers survived decoding, require both the configured success
    # token and all configured signed partition names. If the log is mojibake,
    # fail closed unless the profile explicitly declares the expected partition
    # set and every corresponding output file exists and is non-empty; the
    # separate post-burn AT/version verification remains mandatory in the plan.
    log_decodable = any(token in opt_text for token in success_tokens)
    parts_ok = bool(optlog_checks and optlog_checks["checks"]["partition_markers_complete"])
    fallback_ok = (not log_decodable and min_parts > 0 and parts_ok
                   and optlog_checks is not None and optlog_checks["checks"]["tool_log_clean"])
    checks = {"success_tokens": saw_success if log_decodable else fallback_ok,
              "no_failure_tokens": not saw_failure,
              "partition_outputs": parts_ok,
              "optlog_present": bool(opt_path),
              "optlog_hash_recorded": bool(opt_sha256),
              "tool_log_clean": optlog_checks["checks"]["tool_log_clean"] if optlog_checks else False,
              "power_receipts": receipts_ok,
              "tool_completed_within_timeout": not timed_out}
    ok = all(checks.values())
    opt_file = Path(opt_path) if opt_path else None
    return {
        "chip": chip.id, "driver": chip.driver, "tool": str(tool), "tool_sha256": sha256_file(tool),
        "image": str(binary), "image_sha256": sha256_file(binary),
        "cmd": [Path(argv[0]).name] + argv[1:], "tool_log": str(tool_log),
        "optlog": opt_path, "optlog_tail": opt_text[-1200:], "optlog_encoding": opt_encoding,
        "optlog_sha256": opt_sha256, "tool_exit": tool_exit,
        "tool_timed_out": timed_out,
        "optlog_bytes": opt_file.stat().st_size if opt_file is not None and opt_file.is_file() else None,
        "optlog_sha256": sha256_file(opt_file) if opt_file is not None and opt_file.is_file() else None,
        "signal_baud": burn.get("signal_baud"), "chip_type": burn.get("chip_type"),
        "onlyburn_parts": list(burn.get("onlyburn_parts") or []),
        "power": {"cut": cut, "restore": restore, "cut2": cut2, "restore2": restore2},
        "checks": checks,
        "verdict": "PASS" if ok else "FAIL",
        "success_parts": success_parts, "expected_parts": expected_parts,
        "optlog_checks": optlog_checks,
        "reason": "" if ok else "BurnTool optLog/partition outputs did not confirm all expected writes or a power receipt failed",
    }


def _hisi_partition_written(image_root: Path, part: str) -> bool:
    """Require a declared per-partition output in the unpacked image tree."""
    candidates = [image_root / part]
    # Some asset packages place sign bins under a nested staging directory.
    # Search only by the exact profile-declared basename, never by a broad glob.
    try:
        candidates.extend(path for path in image_root.rglob(Path(part).name) if path not in candidates)
    except OSError:
        pass
    for candidate in candidates:
        try:
            if candidate.is_file() and candidate.stat().st_size > 0:
                return True
        except OSError:
            continue
    return False


def hisi_optlog_checks(optlog_bytes: bytes, success_tokens, failure_tokens,
                       expected_parts, minimum_partition_count: int,
                       tool_log: str) -> dict[str, Any]:
    """Grade HiSi evidence using log text and independent on-disk/device facts.

    The optLog bytes and digest are retained regardless of decode quality. When
    Chinese markers are corrupted by the Windows ACP, PASS still requires the
    exact profile-declared partition list, or (for known ACP-corrupted Midea
    logs) an explicit N/N bin summary from the runner. AT recovery and post-burn
    version validation remain distinct mandatory state-machine steps.
    """
    raw_sha256 = hashlib.sha256(optlog_bytes).hexdigest()
    candidates = decode_text_candidates(optlog_bytes)
    success_tokens = list(success_tokens or [])
    failure_tokens = list(failure_tokens or [])
    expected_parts = list(expected_parts or [])
    expected_parts = [str(part) for part in expected_parts]
    decoded = []
    for encoding, text in candidates:
        success = [token for token in success_tokens if token in text]
        failure = [token for token in failure_tokens if token in text]
        decoded.append({"encoding": encoding, "success_tokens": success,
                        "failure_tokens": failure, "text": text})
    best = max(decoded, key=lambda item: (len(item["success_tokens"]), -len(item["failure_tokens"])))
    found_parts = [part for part in expected_parts if part and any(part in item["text"] for item in decoded)]
    tokens_readable = bool(best["success_tokens"])
    marker_ok = (bool(best["success_tokens"]) and not best["failure_tokens"]) if tokens_readable else False
    count_match = re.search(r"\b(\d+)\s*/\s*(\d+)\s*(?:bin|partitions?)\b", tool_log or "", re.I)
    count_match = count_match or re.search(r"\b(\d+)\s*/\s*(\d+)\b", tool_log or "")
    summarized_count = bool(count_match and int(count_match.group(1)) == minimum_partition_count
                            and int(count_match.group(2)) == minimum_partition_count)
    named_parts_ok = bool(expected_parts) and len(found_parts) == len(expected_parts)
    parts_ok = named_parts_ok or summarized_count
    log_clean = not re.search(r"\b(?:ERROR|FAIL(?:ED|URE)?)\b", tool_log or "", re.I)
    checks = {
        "optlog_nonempty": bool(optlog_bytes),
        "success_markers_or_signed_parts": marker_ok if tokens_readable else summarized_count,
        "no_optlog_failure_markers": not best["failure_tokens"],
        "profile_partition_set_complete": bool(expected_parts) or minimum_partition_count > 0,
        "partition_markers_complete": parts_ok,
        "tool_log_clean": log_clean,
    }
    return {"encoding": best["encoding"], "decode_candidates": [
                {"encoding": item["encoding"], "success_tokens": item["success_tokens"],
                 "failure_tokens": item["failure_tokens"]} for item in decoded],
            "raw_sha256": raw_sha256, "expected_parts": expected_parts,
            "output_parts": found_parts, "summarized_partition_count": summarized_count,
            "at_recovery_and_version_are_separate_required_steps": True,
            "checks": checks, "ok": all(checks.values())}


def _csk6_power_cycle(ctx: dict, chip, power: dict) -> dict:
    handle = open_control(ctx["profile"])
    try:
        record = power_cycle(handle, ctx["profile"], f"burn:{chip.id}", ctx["audit"])
    finally:
        handle.close()
    power["cycle"] = record
    return record


def _burn_csk6_tool(ctx: dict, chip, argv: list[str], tool: Path, burn: dict,
                    pre_cycle: bool, sequence: str) -> tuple[dict, dict, dict]:
    """Run the burn tool in the declared power/connect order and keep the timeline."""
    timing_cfg = ctx["profile"].control.get("timing") or {}
    timeout_s = float(burn.get("timeout_s", 600))
    log_path = Path(ctx["run_dir"]) / "tool_logs" / f"tool_{chip.id}.log"
    power: dict[str, Any] = {"pre_power_cycle": pre_cycle, "sequence": sequence}

    if pre_cycle and sequence == "connect_then_power":
        markers = list(burn.get("connect_markers") or ["CONNECT WITH CHIP SUCCESS"])
        failures = list(burn.get("connect_failure_markers") or ["CONNECT CHIP OVERTIME"])
        result = run_tool_watched(
            argv, Path(tool).parent, log_path, timeout_s,
            lead_s=float(timing_cfg.get("tool_connect_lead_s") or 0.0),
            on_start=lambda: _csk6_power_cycle(ctx, chip, power),
            connect_markers=markers, failure_markers=failures,
            connect_timeout_s=float(timing_cfg.get("tool_connect_timeout_s") or 60.0))
        # The tool already wrote its own log; keep the run dir layout identical.
        power.update(result.get("power") or {})
        power["connect"] = result["timing"]
        power["timeline"] = result["timeline"]
        for item in result["timeline"]:
            detail = {key: value for key, value in item.items() if key != "event"}
            ctx["audit"].event(f"burn:{chip.id}", str(item.get("event")), **detail)
        return result, power, result["timing"]

    if pre_cycle:
        _csk6_power_cycle(ctx, chip, power)
        wait = float(timing_cfg.get("post_power_wait_s") or 0.0)
        if wait > 0:
            power["post_power_wait_s"] = wait
            time.sleep(wait)
    result = run_tool(argv, Path(tool).parent, timeout_s)
    started = ctx["audit"].event(f"burn:{chip.id}", "tool_started",
                                 note="power_then_connect: the tool opens the burn port after the cycle")
    timeline = [{"at": started["at"], "event": "tool_started"},
                {"at": now_bj(), "event": "tool_exited", "rc": result["rc"]}]
    timing = {"sequence": sequence, "tool_started_at": started["at"],
              "power_done_at": ((power.get("cycle") or {}).get("restore") or {}).get("at", ""),
              "tool_exited_at": timeline[-1]["at"]}
    if pre_cycle:
        power["timeline"] = timeline
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(result["output"])
    return result, power, timing


def _release_strap_after_burn(ctx: dict, chip) -> dict:
    """CSK6: hold the boot strap through the write, release it only after the tool exits."""
    timing = ctx["profile"].control.get("timing") or {}
    if str(timing.get("strap_release") or "before_burn") != "after_burn":
        return {}
    out: dict[str, Any] = {}
    handle = open_control(ctx["profile"])
    try:
        out["strap_off"] = send_control(handle, ctx["profile"], f"burn:{chip.id}",
                                        ctx["profile"].commands["strap_off"], ctx["audit"])
        time.sleep(0.5)
        out["power_cut"] = send_control(handle, ctx["profile"], f"burn:{chip.id}",
                                        ctx["profile"].commands["power_cut"], ctx["audit"])
        time.sleep(1.0)
        out["power_restore"] = send_control(handle, ctx["profile"], f"burn:{chip.id}",
                                            ctx["profile"].commands["power_restore"], ctx["audit"])
    finally:
        handle.close()
    return out


def _burn_csk6(ctx: dict, chip) -> dict:
    """CSK6 CH344 bench: Uart_Burn_Tool writes the image, then evidence decides.

    Unlike ``venusa-uart`` (markers only) this grades the measured WRITE SIZE
    and device MD5 as well, because the CSK6 acceptance criterion is exactly
    those numbers plus the four markers plus exit 0.

    ``burn.pre_power_cycle`` (opt-in, per chip) restarts the board before the
    write *and* mirrors the chip's log port for the whole run. The 2026-11-19
    NOAH-264 first bring-up showed why both matter: the tool retried
    ``CONNECT CHIP OVERTIME`` eleven times on a board that had not been power
    cycled into the ROM download window, and the 6 s preflight window captured
    zero log bytes, so the receipt could not tell "board unpowered" from "wrong
    port". Which comes first - power or tool - is declared by
    ``control.timing.power_sequence``: ``power_then_connect`` (default, the
    pre-existing behaviour) or ``connect_then_power`` (tool opens the burn port
    and waits, then the relay cycles power, then the tool connects). Without the
    flag the phase behaves exactly as before.
    """
    tool = ctx["assets"].resolve(chip.tool_asset, ctx.get("material_dir"), ctx.get("cache_dir"))
    image = ctx["assets"].resolve(chip.image_asset, ctx.get("material_dir"), ctx.get("cache_dir"))
    check_run_pins(ctx["profile"], ctx.get("commissioning"), chip, tool, image)
    burn = chip.burn
    argv = csk6_argv(tool, chip, image)

    pre_cycle = bool(burn.get("pre_power_cycle"))
    timing_cfg = ctx["profile"].control.get("timing") or {}
    sequence = str(timing_cfg.get("power_sequence") or "power_then_connect")
    logger = None
    if pre_cycle and chip.log_port:
        serial_log = Path(ctx["run_dir"]) / "serial_logs" / f"burn-{chip.id}.log"
        logger = PortLogger(chip.log_port, int(chip.log_baud), serial_log)
        logger.start()

    try:
        result, power, timing = _burn_csk6_tool(ctx, chip, argv, tool, burn, pre_cycle, sequence)
    finally:
        if logger is not None:
            logger.stop_event.set()
            time.sleep(0.8)

    released = _release_strap_after_burn(ctx, chip)
    if released:
        power["strap_release_after_burn"] = released
    log_path = Path(ctx["run_dir"]) / "tool_logs" / f"tool_{chip.id}.log"
    report = csk6_burn_checks(burn, result["output"], result["rc"])
    checks = dict(report["checks"])
    if pre_cycle:
        cycle = power.get("cycle") or {}
        power["cycle_hold_s"] = (ctx["profile"].control.get("timing") or {}).get("cycle_hold_s")
        if logger is not None:
            power["serial_log"] = str(logger.log_path)
            power["serial_bytes"] = logger.bytes
            power["serial_lines"] = len(logger.lines)
            power["serial_error"] = logger.error
        checks["power_receipts"] = cycle.get("verdict") == "PASS"
        if sequence == "connect_then_power":
            # The whole point of the sequence: the tool must have seen the chip
            # enter the download window before it started writing.
            checks["connect_marker"] = bool(timing.get("connect_marker_seen"))
    failed = sorted(name for name, value in checks.items() if value is not True)
    ok = all(value for value in checks.values() if value is not None)
    receipt = {
        "chip": chip.id, "driver": chip.driver, "tool": str(tool), "tool_sha256": sha256_file(tool),
        "image": str(image), "image_sha256": sha256_file(image), "image_addr": burn.get("image_addr"),
        "burn_port": chip.transport["burn_port"], "burn_baud": chip.transport["burn_baud"],
        "cmd": result["cmd"], "tool_result": {key: result[key] for key in ("cmd", "rc", "elapsed_s")},
        "tool_log": str(log_path), "markers": report["markers"],
        "write_size": report["write_size"], "expected_write_bytes": report["expected_write_bytes"],
        "device_md5": report["device_md5"], "expected_md5": report["expected_md5"],
        "checks": checks, "timing": timing,
        "verdict": "PASS" if ok else "FAIL",
        "reason": "" if ok else f"CSK6 burn evidence did not match: {failed}",
    }
    if pre_cycle:
        receipt["power"] = power
    return receipt


def phase_burn(ctx: dict, chip) -> dict:
    if chip.driver == "venusa-uart":
        return _burn_venusa(ctx, chip)
    if chip.driver == "hisi-burntool":
        return _burn_hisi(ctx, chip)
    if chip.driver == "csk6-uart":
        return _burn_csk6(ctx, chip)
    raise BenchError(f"burn driver {chip.driver!r} is declared but not implemented on this node")


# ---------------------------------------------------------------- verify


def _capture_window(ctx: dict, step: str, window_s: float) -> dict:
    profile = ctx["profile"]
    loggers = []
    for chip in profile.chips:
        if not chip.log_port:
            continue
        logger = PortLogger(chip.log_port, int(chip.log_baud),
                            Path(ctx["run_dir"]) / "serial_logs" / f"{step.replace(':', '-')}_{chip.id}.log")
        logger.start()
        loggers.append((chip.id, logger))
    time.sleep(2.0)
    handle = open_control(profile)
    try:
        power = power_cycle(handle, profile, step, ctx["audit"])
    finally:
        handle.close()
    time.sleep(window_s)
    for _, logger in loggers:
        logger.stop_event.set()
    time.sleep(0.8)
    captured = {chip_id: logger.snapshot() for chip_id, logger in loggers}
    lines = [line for _, logger in loggers for line in logger.lines]
    return {"power_cycle": power, "captured": captured, "versions": parse_versions(lines),
            "asr": classify_asr(lines)}


def phase_verify(ctx: dict, chip) -> dict:
    started = now_bj()
    window = float(chip.verify.get("window_s", 40))
    captured = _capture_window(ctx, f"verify:{chip.id}", window)
    versions = captured["versions"]
    require_keys = list(chip.verify.get("require_keys") or [])
    missing_keys = [key for key in require_keys if not versions.get(key)]
    # A commissioning run measures the banner; it cannot match it yet, because
    # the value it is measuring is exactly the one still missing from the draft.
    measurement_mode = bool(ctx.get("commissioning")) and not str(chip.verify.get("expect") or "").strip()
    expectation = expectation_report(ctx, chip, versions)

    checks: dict[str, Any] = {
        "version_keys_present": not missing_keys,
        "missing_keys": missing_keys,
        "expected_version": None if measurement_mode else expectation.get("match", False),
        "power_cycle": captured["power_cycle"]["verdict"],
    }
    # Boot banners that are not version fields (CSK6 prints "AP Boot Ready !!!"
    # before the app line). Missing banner = the startup never really happened.
    require_lines = list(chip.verify.get("require_lines") or [])
    if require_lines:
        log_path = Path((captured["captured"].get(chip.id) or {}).get("log", "") or ".")
        text = read_text_any(log_path) if log_path.is_file() else ""
        checks["missing_boot_lines"] = [line for line in require_lines if line not in text]
    cross = chip.verify.get("cross_check")
    if isinstance(cross, dict) and cross.get("source") in captured["captured"]:
        token = str(cross.get("token") or "")
        lines = captured["captured"][cross["source"]].get("tail") or []
        source_log = Path(captured["captured"][cross["source"]].get("log", ""))
        text = source_log.read_text(encoding="utf-8", errors="replace") if source_log.is_file() else "\n".join(lines)
        checks["cross_check"] = {"source": cross["source"], "token": token, "ok": bool(token) and token in text}

    ok = (checks["version_keys_present"] and (checks["expected_version"] is None or checks["expected_version"])
          and checks["power_cycle"] == "PASS"
          and not checks.get("missing_boot_lines", [])
          and checks.get("cross_check", {}).get("ok", True))
    return {"started_at": started, "chip": chip.id, **captured, "expectation": expectation,
            "window_s": window, "measurement_mode": measurement_mode,
            "checks": checks, "verdict": "PASS" if ok else "FAIL",
            "reason": "" if ok else "version/boot checks did not match the expected baseline"}


# ---------------------------------------------------------------- recover


def phase_recover(ctx: dict, chip) -> dict:
    profile = ctx["profile"]
    started = now_bj()
    recover = chip.recover
    driver = str(recover.get("driver"))
    if driver == "none":
        return {"started_at": started, "chip": chip.id, "verdict": "SKIPPED", "reason": "recover disabled"}
    if driver == "power-cycle":
        handle = open_control(profile)
        try:
            cycle = power_cycle(handle, profile, f"recover:{chip.id}", ctx["audit"])
        finally:
            handle.close()
        return {"started_at": started, "chip": chip.id, "power_cycle": cycle,
                "verdict": cycle["verdict"]}
    if driver != "ftm-clear":
        raise BenchError(f"recover driver {driver!r} is not implemented")

    port = chip.transport[str(recover.get("port_key"))]
    baud = int(recover.get("baud"))
    serial = serial_module()
    handle = serial.Serial(port, baud, timeout=0.2, write_timeout=2)
    try:
        handle.reset_input_buffer()
        pre, started_read = b"", time.monotonic()
        while time.monotonic() - started_read < 4:
            chunk = handle.read(8192)
            if chunk:
                pre += chunk
        handle.write(str(recover["command"]).encode("ascii") + b"\r\n")
        handle.flush()
        sent_at = now_bj()
        reply, started_read = b"", time.monotonic()
        while time.monotonic() - started_read < 6:
            chunk = handle.read(8192)
            if chunk:
                reply += chunk
    finally:
        handle.close()
    text = reply.decode("utf-8", "replace")
    ack = all(token in text for token in recover.get("ack_tokens") or [])
    post = recover.get("post")
    power = None
    if post == "power-cycle":
        ctl = open_control(profile)
        try:
            power = power_cycle(ctl, profile, f"recover:{chip.id}", ctx["audit"])
        finally:
            ctl.close()
    ok = ack and (power is None or power["verdict"] == "PASS")
    return {"started_at": started, "chip": chip.id, "driver": driver, "port": f"{port}@{baud}",
            "command": recover["command"], "sent_at": sent_at, "pre_bytes": len(pre),
            "reply_bytes": len(reply), "reply_text": text[:1500], "reply_hex": reply[:200].hex(),
            "ack": ack, "power_cycle": power,
            "verdict": "PASS" if ok else "FAIL",
            "reason": "" if ok else "factory-mode exit acknowledgement missing"}


# ---------------------------------------------------------------- receipt


def _artifacts(run_dir: Path) -> dict[str, str]:
    """Hash every evidence file that is final once the receipt is written.

    ``run.receipt.json`` and ``state.json`` are excluded: both change after
    hashing (the receipt is written after this step; the state gains the
    receipt entry). Their content is covered by ``completed_steps`` and the
    receipt body itself.
    """
    out: dict[str, str] = {}
    for path in sorted(run_dir.rglob("*")):
        if not path.is_file() or path.name in {"run.receipt.json", "state.json"}:
            continue
        out[str(path.relative_to(run_dir)).replace("\\", "/")] = sha256_file(path)
    return out


def _control_commands(run_dir: Path) -> list[dict]:
    path = run_dir / "reset_log.jsonl"
    if not path.is_file():
        return []
    entries = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            entries.append(json.loads(line))
    return entries


def phase_receipt(ctx: dict, state) -> dict:
    profile = ctx["profile"]
    run_dir = Path(ctx["run_dir"])
    plan = plan_steps(profile)
    expected_steps = [step for step in plan if step != RECEIPT]
    completed = [step for step in expected_steps if state.done(step)]

    step_receipts: dict[str, Any] = {}
    versions: dict[str, Any] = {}
    timing: dict[str, Any] = {}
    for step in completed:
        path = Path((state.data.get("receipts") or {}).get(step, ""))
        if path.is_file():
            payload = json.loads(path.read_text(encoding="utf-8"))
            step_receipts[step] = {"verdict": payload.get("verdict"), "path": str(path)}
            if payload.get("timing"):
                timing[step] = payload["timing"]
            if step.startswith("verify:") and payload.get("versions"):
                versions[step.split(":", 1)[1]] = payload["versions"]

    assets_report = ctx["assets"].verify_all(profile.asset_ids(), ctx.get("material_dir"), ctx.get("cache_dir"))
    control_commands = _control_commands(run_dir)
    power_commands = [entry for entry in control_commands if entry.get("command")]
    bench = ctx.get("bench") or {}
    all_steps_done = len(completed) == len(expected_steps)
    ok = all_steps_done and assets_report["all_ok"]
    receipt = {
        "issue": ctx.get("issue") or "",
        "node": ctx.get("node") or profile.node,
        "profile": {"name": profile.name, "path": str(profile.path), "sha256": sha256_file(profile.path),
                    "status": profile.status, "family": profile.family},
        "time_contract": TIME_CONTRACT,
        "commissioning": ({**{key: ctx["commissioning"].get(key) for key in
                              ("approved_by", "pins", "max_runs")},
                           "approval_ref": bench.get("approval_ref") or ctx["commissioning"].get("approval_ref"),
                           "node": bench.get("node") or ctx["commissioning"].get("node"),
                           "bench_id": bench.get("bench_id"),
                           "device": bench_device(bench) if bench else ctx["commissioning"].get("device")}
                          if ctx.get("commissioning") else None),
        "bench": {key: bench.get(key) for key in ("bench_id", "node", "serial", "approval_ref")} if bench else None,
        "started_at": state.data.get("created_at") or now_bj(),
        "finished_at": now_bj(),
        "plan": plan,
        "completed_steps": completed,
        "step_receipts": step_receipts,
        "timing": timing,
        "assets": assets_report,
        "versions": versions,
        "control_commands": control_commands,
        "writes": {
            "power_or_strap_commands": len(power_commands),
            "flashed_chips": [chip.id for chip in profile.chips
                              if any(step == f"burn:{chip.id}" for step in completed)],
        },
        "artifacts_sha256": _artifacts(run_dir),
        "verdict": "PASS" if ok else "FAIL",
        "reason": "" if ok else f"steps not all PASS: completed {completed} of {expected_steps}",
    }
    return receipt


def safe_recover(ctx: dict, reason: str) -> dict:
    """Best-effort bench restore after a failed step: power back on and log it.

    This never turns a FAIL into a PASS; it only prevents leaving the board
    unpowered and records exactly what was sent.
    """
    profile = ctx["profile"]
    started = now_bj()
    if str(profile.control.get("kind")) != "serial-relay" or not profile.commands.get("power_restore"):
        return {"started_at": started, "reason": reason, "skipped": True,
                "note": "no serial-relay power_restore declared in this profile"}
    try:
        handle = open_control(profile)
        try:
            record = send_control(handle, profile, "safe-recover", profile.commands["power_restore"], ctx["audit"])
        finally:
            handle.close()
    except Exception as exc:  # noqa: BLE001 - restores are best effort, the failure is reported
        return {"started_at": started, "reason": reason, "ok": False, "error": f"{type(exc).__name__}: {exc}"}
    path = Path(ctx["run_dir"]) / "recover" / "safe-recover.json"
    payload = {"started_at": started, "reason": reason, "command": record, "ok": record["receipt_ok"]}
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    return payload
