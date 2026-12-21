"""Phase implementations: preflight, boot, burn, verify, recover, receipt.

The drivers are generic in shape and profile-driven in detail; the verified
tool families are:

  ``venusa-uart``    Uart_Burn_Tool ... -b <baud> -p <port> -f <image> -a <addr>
  ``hisi-burntool``  BurnTool.exe -com:<n> -bin:<file> -signalbaud:<baud> -chiptype:<id>
  ``external-tool``  profile-supplied argv template; cskburn is one instance

``csk6-batch`` is declared in the profile schema but refused as a write
driver until a Media bench has been measured on this node.

``csk6-uart`` drives the CSK6 CH344 bench through the same Uart_Burn_Tool
family and grades the run mechanically: exit 0, the profile's success
markers, the measured WRITE SIZE and the device MD5 must all agree
(kb-knowledge-368ec0d51d2c). A partial match is FAIL, never PASS.

``external-tool`` runs any tool shipped as a task asset (for example the
CSK6012/arcs Linux x86_64 ``cskburn`` ELF). The profile supplies the argv
template, the success markers and the optional expected md5/byte count; the
``runtime`` block gates the node os/arch and can require an ELF header.
``arcs-cskburn`` remains as an alias so older profiles keep working.
"""
from __future__ import annotations

import json
import os
import platform
import re
import signal
import subprocess
import time
from pathlib import Path
from typing import Any

from .bench import (BenchError, PortLogger, line_end_bytes, open_control, power_cycle,
                    run_tool, run_tool_watched, send_control, serial_module)
from .commission import bench_device, check_run_pins
from .contract import (SCHEMAS, TIME_CONTRACT, classify_asr, now_bj, parse_versions,
                       read_text_any, sha256_file, write_text_nl)
from .device_snapshot import com_number
from .state import RECEIPT, plan_steps


def _step_receipt(ctx: dict, step: str, receipt: dict) -> Path:
    name = step.replace(":", "-")
    path = Path(ctx["run_dir"]) / "steps" / f"{name}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"schema": SCHEMAS["phase"], "step": step, "at": now_bj(), **receipt}
    write_text_nl(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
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
    if expected == "*":
        return bool(got)
    if expected.endswith("*"):
        return got.lower().startswith(expected[:-1].lower())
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
#: default VenusA/CSK7 argv. The old T2A/T2B flow puts ``-s`` first, then the
#: measured Uart_Burn_Tool flags and finally the image address; a profile that
#: needs a different order writes ``burn.argv_template`` instead.
VENUSA_ARGV_DEFAULT = ["-b", "{baud}", "-p", "{port}", "-f", "{image}", "-a", "{addr}"]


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


def _uart_argv(tool: Path, chip, image: Path, template: list[str]) -> list[str]:
    values = {"tool": str(tool), "baud": str(chip.transport["burn_baud"]),
              "port": str(chip.transport["burn_port"]), "image": str(image),
              "addr": str(chip.burn.get("image_addr"))}
    try:
        args = [str(item).format(**values) for item in template]
    except (KeyError, IndexError, ValueError) as exc:
        raise BenchError(f"burn.argv_template has an unknown placeholder: {exc}") from exc
    # Uart_Burn_Tool rejects `-a <addr>` for .hex images ("Hex file not require -a option");
    # the address only applies to .img payloads.
    if Path(image).suffix.lower() == ".hex":
        args = _argv_drop_flag(args, "-a")
    return [str(tool)] + args


def venusa_argv(tool: Path, chip, image: Path) -> list[str]:
    burn = chip.burn
    template = burn.get("argv_template")
    if not template:
        template = (["-b", "{baud}", "-p", "{port}", "-f", "{image}"]
                    + [str(item) for item in burn.get("tool_args") or []]
                    + ["-a", "{addr}"])
    return _uart_argv(tool, chip, image, template)


def csk6_argv(tool: Path, chip, image: Path) -> list[str]:
    return _uart_argv(tool, chip, image, chip.burn.get("argv_template") or CSK6_ARGV_DEFAULT)


# ---------------------------------------------------------------- cskburn helpers

CSKBURN_ARGV_DEFAULT = ["-C", "arcs", "-s", "{port}", "-b", "{baud}",
                        "--verify-all", "{addr}", "{image}", "--unlock"]
CSKBURN_PERCENT = re.compile(r"(\d+(?:\.\d+)?)\s*%")
CSKBURN_MD5 = re.compile(r"md5\s*\(([^)]*)\)\s*:\s*([0-9a-fA-F]{32})", re.I)
CSKBURN_RANGE = re.compile(r"md5\s*\(\s*(0x[0-9a-fA-F]+)\s*-\s*(0x[0-9a-fA-F]+)\s*\)", re.I)


def parse_cskburn_percent(text: str) -> float | None:
    matches = CSKBURN_PERCENT.findall(text or "")
    return float(matches[-1]) if matches else None


def parse_cskburn_md5(text: str) -> str | None:
    matches = CSKBURN_MD5.findall(text or "")
    return matches[-1][1].lower() if matches else None


def parse_cskburn_range_bytes(text: str) -> int | None:
    matches = CSKBURN_RANGE.findall(text or "")
    if not matches:
        return None
    start, end = matches[-1]
    return int(end, 16) - int(start, 16)


def cskburn_burn_checks(burn: dict, output: str, rc: int, *,
                        require_progress: bool = True,
                        require_finished: bool = True) -> dict[str, Any]:
    """Grade one external tool run from its own stdout/stderr. Pure function.

    The profile decides which evidence is required. The defaults match cskburn
    (progress line plus ``Finished``); a different tool turns those off.
    """
    text = output or ""
    markers = {marker: marker in text for marker in burn.get("success_markers") or []}
    percent = parse_cskburn_percent(text)
    device_md5 = parse_cskburn_md5(text)
    range_bytes = parse_cskburn_range_bytes(text)
    expected_md5 = str(burn.get("expected_md5") or "").lower()
    if expected_md5.startswith("0x"):
        expected_md5 = expected_md5[2:]
    expected_bytes = burn.get("expected_write_bytes")
    checks: dict[str, Any] = {"exit_zero": rc == 0}
    if require_finished:
        checks["finished"] = "Finished" in text
    if require_progress:
        checks["progress_complete"] = percent is not None and percent >= 100.0
    checks["markers"] = bool(markers) and all(markers.values())
    if expected_md5:
        checks["device_md5"] = device_md5 is not None
        checks["expected_md5"] = device_md5 == expected_md5
    if expected_bytes is not None:
        checks["write_bytes"] = range_bytes == expected_bytes
    return {"markers": markers, "progress_percent": percent, "device_md5": device_md5,
            "range_bytes": range_bytes, "expected_md5": expected_md5 or None,
            "expected_write_bytes": expected_bytes, "checks": checks,
            "ok": all(value for value in checks.values() if value is not None)}


def cskburn_argv(tool: Path, chip, image: Path) -> list[str]:
    return _uart_argv(tool, chip, image, chip.burn.get("argv_template") or CSKBURN_ARGV_DEFAULT)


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
    markers = {marker: marker in result["output"] for marker in burn.get("success_markers") or []}
    log_path = Path(ctx["run_dir"]) / "tool_logs" / f"tool_{chip.id}.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    write_text_nl(log_path, result["output"])
    ok = result["rc"] == 0 and bool(markers) and all(markers.values())
    return {
        "chip": chip.id, "driver": chip.driver, "tool": str(tool), "tool_sha256": sha256_file(tool),
        "image": str(image), "image_sha256": sha256_file(image), "image_addr": burn.get("image_addr"),
        "burn_port": chip.transport["burn_port"], "burn_baud": chip.transport["burn_baud"],
        "cmd": [Path(argv[0]).name] + argv[1:],
        "tool_result": {key: result[key] for key in ("cmd", "rc", "elapsed_s")},
        "tool_log": str(log_path), "markers": markers,
        "verdict": "PASS" if ok else "FAIL",
        "reason": "" if ok else "tool exit/output markers did not confirm a successful flash",
    }


def _normalized_arch() -> str:
    machine = platform.machine().lower()
    return {"amd64": "x86_64", "x64": "x86_64", "arm64": "aarch64"}.get(machine, machine)


def _burn_external(ctx: dict, chip) -> dict:
    """Run a profile-supplied external burn tool and grade its evidence.

    There is no per-tool code: the profile carries the argv template, the
    success markers and the optional expected md5/bytes, and its ``runtime``
    block decides which node may execute the tool.
    """
    profile = ctx["profile"]
    runtime = dict(profile.raw.get("runtime") or {})
    current_os = "windows" if os.name == "nt" else platform.system().lower()
    current_arch = _normalized_arch()
    want_os = str(runtime.get("os") or "").strip().lower()
    want_arch = str(runtime.get("arch") or "").strip().lower()
    if want_os and want_os != current_os:
        raise BenchError(
            f"{profile.name}: external tool requires os={want_os}, node is {current_os}; "
            "do not substitute a different build of the same tool"
        )
    if want_arch and want_arch != current_arch:
        raise BenchError(
            f"{profile.name}: external tool requires arch={want_arch}, node is {current_arch}"
        )
    burn = chip.burn
    tool = ctx["assets"].resolve(chip.tool_asset, ctx.get("material_dir"), ctx.get("cache_dir"))
    image = ctx["assets"].resolve(chip.image_asset, ctx.get("material_dir"), ctx.get("cache_dir"))
    check_run_pins(profile, ctx.get("commissioning"), chip, tool, image)
    if runtime.get("require_elf"):
        try:
            magic = Path(tool).read_bytes()[:4]
        except OSError as exc:
            raise BenchError(f"cannot read tool asset {tool}: {exc}") from exc
        if magic != b"\x7fELF":
            raise BenchError(f"{chip.tool_asset} asset is not a Linux ELF: {tool} (magic={magic!r})")
    if runtime.get("ensure_executable", os.name != "nt") and not os.access(tool, os.X_OK):
        try:
            os.chmod(tool, 0o755)
        except OSError as exc:
            raise BenchError(f"cannot make tool executable: {tool}: {exc}") from exc

    argv = _uart_argv(tool, chip, image, chip.burn.get("argv_template") or [])
    logger = None
    if burn.get("capture_serial") and chip.log_port:
        logger = PortLogger(
            chip.log_port, int(chip.log_baud),
            Path(ctx["run_dir"]) / "serial_logs" / f"burn-{chip.id}.log",
        )
        logger.start()

    try:
        result = run_tool(argv, Path(tool).parent, float(burn.get("timeout_s", 600)))
    finally:
        if logger is not None:
            logger.stop_event.set()
            time.sleep(0.8)

    log_path = Path(ctx["run_dir"]) / "tool_logs" / f"tool_{chip.id}.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    write_text_nl(log_path, result["output"])
    report = cskburn_burn_checks(
        burn, result["output"], result["rc"],
        require_progress=bool(burn.get("require_progress", False)),
        require_finished=bool(burn.get("require_finished", False)),
    )
    failed = sorted(name for name, value in report["checks"].items() if value is not True)
    receipt = {
        "chip": chip.id, "driver": chip.driver, "tool": str(tool), "tool_sha256": sha256_file(tool),
        "image": str(image), "image_sha256": sha256_file(image), "image_addr": burn.get("image_addr"),
        "platform": f"{want_os or current_os}-{want_arch or current_arch}",
        "burn_port": chip.transport["burn_port"], "burn_baud": chip.transport["burn_baud"],
        "cmd": result["cmd"], "tool_result": {key: result[key] for key in ("cmd", "rc", "elapsed_s")},
        "tool_log": str(log_path), "markers": report["markers"],
        "progress_percent": report["progress_percent"], "device_md5": report["device_md5"],
        "range_bytes": report["range_bytes"], "expected_md5": report["expected_md5"],
        "expected_write_bytes": report["expected_write_bytes"],
        "checks": report["checks"],
        "verdict": "PASS" if report["ok"] else "FAIL",
        "reason": "" if report["ok"] else f"{chip.tool_asset} evidence did not match: {failed}",
    }
    if logger is not None:
        receipt["serial"] = logger.snapshot()
    return receipt


def _burn_arcs(ctx: dict, chip) -> dict:
    """Deprecated alias: the arcs bench runs through the external-tool driver."""
    return _burn_external(ctx, chip)


OPT_RESULT = re.compile(r"烧写结果\s*[：:]\s*(成功|失败)")
NUMBERED_PART = re.compile(r"(?m)^\s*(\d+)\.\s*([^\r\n]+?)\s*$")
PARTITION_HEADER = re.compile(r"(?mi)^\s*(?:烧写bin文件|\?+bin\?+)\s*:?\s*$")
PARTITION_STOP = re.compile(r"(?mi)^\s*(?:COM\??\s*:|烧写结果|\?{2,}\s*:)")


def optlog_last_result(text: str) -> tuple[str, int]:
    """Return the last ``烧写结果`` value and how many attempts the log shows."""
    matches = OPT_RESULT.findall(text or "")
    return (matches[-1] if matches else ""), len(matches)


def _last_numbered_block(text: str) -> list[str]:
    """Return the last contiguous numbered block in a garbled optLog."""
    last: list[str] = []
    current: list[str] = []
    previous: int | None = None
    for match in NUMBERED_PART.finditer(text or ""):
        index = int(match.group(1))
        name = match.group(2).strip()
        if previous is not None and index == previous + 1:
            current.append(name)
        else:
            current = [name]
        previous = index
        last = list(current)
    return last


def optlog_parts(text: str) -> list[str]:
    """Parse the numbered partition list from the last ``烧写bin文件`` block.

    BurnTool keeps retries in one optLog. The last block is the attempt that
    decides the run; older blocks stay in the raw file but must not be mixed
    into the current partition set. On an ACP-1252 host the Chinese heading is
    written as ``??bin??:``, so the same block must also be found without the
    literal heading. An incomplete final block is returned as-is and therefore
    still fails the exact-partition check.
    """
    headers = list(PARTITION_HEADER.finditer(text or ""))
    if not headers:
        return _last_numbered_block(text)
    tail = text[headers[-1].end():]
    stop = PARTITION_STOP.search(tail)
    section = tail[:stop.start()] if stop else tail
    return [match.group(2).strip() for match in NUMBERED_PART.finditer(section)]


def _last_token_position(text: str, tokens: list[str]) -> int:
    positions = [text.rfind(token) for token in tokens if token and text.rfind(token) >= 0]
    return max(positions) if positions else -1


def hisi_burn_checks(burn: dict, opt_text: str, tool_exit: int | None,
                     receipts_ok: bool, tool_terminated: bool = False) -> dict[str, Any]:
    """Grade one HISI/BurnTool result from optLog plus power receipts.

    The last result wins because BurnTool keeps retries in one log. A profile
    may opt into the structural fallback for ACP-1252-garbled logs; that path
    still requires the exact partition set, a clean tool stop and no failure
    token. BurnTool normally keeps its window open after a successful write, so
    the legacy flow sends Ctrl+C after the final result; an explicit stop is
    therefore equivalent to exit 0 for the structural fallback.
    """
    success_tokens = burn.get("success_tokens") or []
    failure_tokens = burn.get("failure_tokens") or []
    grade_last = bool(burn.get("grade_last_result"))
    success_pos = _last_token_position(opt_text, success_tokens)
    failure_pos = _last_token_position(opt_text, failure_tokens)
    if grade_last:
        saw_success = success_pos >= 0 and success_pos > failure_pos
        saw_failure = failure_pos > success_pos
    else:
        saw_success = success_pos >= 0
        saw_failure = failure_pos >= 0
    last_result, attempts = optlog_last_result(opt_text)
    expected_parts = list(burn.get("onlyburn_parts") or [])
    parts = optlog_parts(opt_text)
    checks = {"success_tokens": saw_success, "no_failure_tokens": not saw_failure,
              "power_receipts": receipts_ok}
    if burn.get("require_parts"):
        checks["onlyburn_parts"] = parts == expected_parts
    structural_success = False
    if burn.get("allow_structural_success") and not saw_success and not saw_failure:
        structural_success = (bool(expected_parts) and parts == expected_parts
                              and (tool_exit == 0 or (tool_exit is None and tool_terminated)))
        checks["success_tokens"] = structural_success
    return {"checks": checks, "structural_success": structural_success,
            "last_result": last_result or None, "attempts": attempts,
            "parts": parts, "expected_parts": expected_parts,
            "ok": all(checks.values())}


def _hisi_failure_reason(checks: dict, tool_exit: int | None,
                         parts: list[str], expected_parts: list[str]) -> str:
    if not checks.get("power_receipts"):
        return "power relay receipt failed"
    if not checks.get("onlyburn_parts"):
        return f"onlyburn partition evidence incomplete ({len(parts)}/{len(expected_parts)})"
    if not checks.get("success_tokens"):
        if tool_exit not in (0, None):
            return f"BurnTool exited with code {tool_exit} before confirming success"
        return "BurnTool optLog did not confirm success"
    return "BurnTool burn checks failed"


def _popen_group_kwargs() -> dict[str, Any]:
    """Start BurnTool in its own group so Ctrl+C reaches only the tool."""
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)}
    return {}


def _stop_tool(proc: subprocess.Popen, timeout_s: float = 10.0) -> dict[str, Any]:
    """Stop a still-running BurnTool without treating a needed stop as failure.

    The legacy T2B flow sends Ctrl+C as soon as the optLog contains the final
    burn result. BurnTool may keep its window open otherwise, so the parent must
    record that intentional stop separately from an unexpected tool crash.
    """
    if proc.poll() is not None:
        return {"mode": "already_exited", "exit": proc.returncode, "terminated": False}
    mode = "terminate"
    try:
        if os.name == "nt":
            proc.send_signal(signal.CTRL_C_EVENT)
            mode = "ctrl_c"
        else:
            proc.terminate()
        try:
            proc.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            proc.terminate()
            mode += "+terminate"
            try:
                proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5.0)
                mode += "+kill"
        return {"mode": mode, "exit": proc.returncode, "terminated": True}
    except Exception as exc:  # noqa: BLE001 - stop failure is evidence, not a crash
        try:
            proc.kill()
            proc.wait(timeout=5.0)
        except Exception:  # noqa: BLE001
            pass
        return {"mode": mode + "+kill", "exit": proc.poll(), "terminated": True,
                "error": f"{type(exc).__name__}: {exc}"}


def hisi_power_timing(burn: dict) -> tuple[float, float]:
    """Return the measured BurnTool start and power-cycle timing in seconds."""
    try:
        kick = float(burn.get("kick_delay_s", 0.8))
        cut = float(burn.get("cut_to_restore_s", 2.0))
    except (TypeError, ValueError) as exc:
        raise BenchError(f"invalid HISI power timing: {exc}") from exc
    if kick < 0 or cut < 0:
        raise BenchError("HISI power timing must be non-negative")
    return kick, cut


def _burn_hisi(ctx: dict, chip) -> dict:
    profile = ctx["profile"]
    tool = ctx["assets"].resolve(chip.tool_asset, ctx.get("material_dir"), ctx.get("cache_dir"))
    binary = ctx["assets"].resolve(chip.image_asset, ctx.get("material_dir"), ctx.get("cache_dir"))
    check_run_pins(profile, ctx.get("commissioning"), chip, tool, binary)
    burn = chip.burn
    kick_delay_s, cut_to_restore_s = hisi_power_timing(burn)
    argv = [str(tool), f"-com:{com_number(chip.transport['burn_port'])}", f"-bin:{binary}",
            f"-signalbaud:{burn.get('signal_baud')}"]
    if burn.get("chip_type") not in (None, ""):
        argv.append(f"-chiptype:{burn.get('chip_type')}")
    argv += [f"-onlyburn:{part}" for part in burn.get("onlyburn_parts") or []]
    out_dir = Path(ctx["run_dir"]) / "tool_logs"
    out_dir.mkdir(parents=True, exist_ok=True)
    tool_log = out_dir / f"tool_{chip.id}.log"
    opt_dir = Path(tool).parent / "optLog"
    before = {item.name for item in opt_dir.glob("optLog_*.txt")} if opt_dir.is_dir() else set()

    with tool_log.open("wb") as sink:
        proc = subprocess.Popen(argv, cwd=str(Path(tool).parent), stdout=sink,
                                stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                **_popen_group_kwargs())
    time.sleep(kick_delay_s)
    handle = open_control(profile)
    try:
        cut = send_control(handle, profile, f"burn:{chip.id}", profile.commands["power_cut"], ctx["audit"])
        time.sleep(cut_to_restore_s)
        restore = send_control(handle, profile, f"burn:{chip.id}", profile.commands["power_restore"], ctx["audit"])
    finally:
        handle.close()

    success_tokens = burn.get("success_tokens") or []
    failure_tokens = burn.get("failure_tokens") or []
    grade_last = bool(burn.get("grade_last_result"))
    started = time.monotonic()
    opt_text, opt_path = "", ""
    tool_terminated = False
    stop_info: dict[str, Any] | None = None
    result_seen_at: float | None = None
    parts_seen_at: float | None = None
    failure_settle_s = float(burn.get("failure_settle_s", 12.0))
    parts_settle_s = float(burn.get("parts_settle_s", 15.0))
    while time.monotonic() - started < float(burn.get("timeout_s", 420)):
        if proc.poll() is not None:
            break
        fresh = [item for item in opt_dir.glob("optLog_*.txt") if item.name not in before] if opt_dir.is_dir() else []
        if fresh:
            newest = max(fresh, key=lambda item: item.stat().st_mtime)
            text = read_text_any(newest)
            opt_path, opt_text = str(newest), text
            last_result, _ = optlog_last_result(text)
            if last_result:
                # A terminal 烧写结果 line is the measured stop point. Success
                # stops immediately; a failure is given a short retry window
                # because BurnTool keeps earlier attempts in the same optLog.
                if any(token in last_result for token in success_tokens) or not grade_last:
                    break
                if result_seen_at is None:
                    result_seen_at = time.monotonic()
                elif time.monotonic() - result_seen_at >= failure_settle_s:
                    break
            elif burn.get("allow_structural_success"):
                # ACP-1252 sometimes garbles the result line but still writes the
                # exact partition list. Wait for the list to stay complete and
                # failure-free before stopping; never infer success from a
                # single early line.
                expected = list(burn.get("onlyburn_parts") or [])
                failure_seen = any(token in text for token in failure_tokens)
                if expected and optlog_parts(text) == expected and not failure_seen:
                    if parts_seen_at is None:
                        parts_seen_at = time.monotonic()
                    elif time.monotonic() - parts_seen_at >= parts_settle_s:
                        break
                else:
                    parts_seen_at = None
        time.sleep(1.0)
    tool_exit = proc.poll()
    if tool_exit is None:
        tool_terminated = True
        stop_info = _stop_tool(proc)
    if not opt_text and opt_dir.is_dir():
        fresh = [item for item in opt_dir.glob("optLog_*.txt") if item.name not in before]
        if fresh:
            newest = max(fresh, key=lambda item: item.stat().st_mtime)
            opt_path, opt_text = str(newest), read_text_any(newest)

    handle = open_control(profile)
    try:
        cut2 = send_control(handle, profile, f"burn:{chip.id}", profile.commands["power_cut"], ctx["audit"])
        time.sleep(cut_to_restore_s)
        restore2 = send_control(handle, profile, f"burn:{chip.id}", profile.commands["power_restore"], ctx["audit"])
    finally:
        handle.close()

    receipts_ok = all(item["receipt_ok"] for item in (cut, restore, cut2, restore2))
    graded = hisi_burn_checks(burn, opt_text, tool_exit, receipts_ok,
                              tool_terminated=tool_terminated)
    checks = graded["checks"]
    structural_success = graded["structural_success"]
    last_result = graded["last_result"]
    attempts = graded["attempts"]
    parts = graded["parts"]
    expected_parts = graded["expected_parts"]
    ok = graded["ok"]
    opt_file = Path(opt_path) if opt_path else None
    return {
        "chip": chip.id, "driver": chip.driver, "tool": str(tool), "tool_sha256": sha256_file(tool),
        "image": str(binary), "image_sha256": sha256_file(binary),
        "cmd": [Path(argv[0]).name] + argv[1:], "tool_log": str(tool_log),
        "optlog": opt_path, "optlog_tail": opt_text[-1200:], "tool_exit": tool_exit,
        "tool_terminated": tool_terminated, "tool_stop": stop_info,
        "optlog_bytes": opt_file.stat().st_size if opt_file is not None and opt_file.is_file() else None,
        "optlog_sha256": sha256_file(opt_file) if opt_file is not None and opt_file.is_file() else None,
        "optlog_last_result": last_result or None, "optlog_attempts": attempts,
        "optlog_parts": parts, "expected_parts": expected_parts,
        "structural_success": structural_success,
        "signal_baud": burn.get("signal_baud"), "chip_type": burn.get("chip_type"),
        "onlyburn_parts": list(burn.get("onlyburn_parts") or []),
        "power": {"cut": cut, "restore": restore, "cut2": cut2, "restore2": restore2},
        "power_timing": {"kick_delay_s": kick_delay_s, "cut_to_restore_s": cut_to_restore_s},
        "checks": checks,
        "verdict": "PASS" if ok else "FAIL",
        "reason": "" if ok else _hisi_failure_reason(checks, tool_exit, parts, expected_parts),
    }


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
    write_text_nl(log_path, result["output"])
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
    if chip.driver in {"arcs-cskburn", "external-tool"}:
        return _burn_external(ctx, chip)
    raise BenchError(f"burn driver {chip.driver!r} is declared but not implemented on this node")


# ---------------------------------------------------------------- verify


def _capture_window(ctx: dict, step: str, window_s: float,
                    probe: dict | None = None, probe_chip: str | None = None) -> dict:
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
    control = getattr(profile, "control", {}) or {}
    if str(control.get("kind")) == "manual":
        power = {
            "verdict": "PASS",
            "mode": "manual",
            "reason": "manual control: no external power action; the burn tool resets the target",
        }
    else:
        handle = open_control(profile)
        try:
            power = power_cycle(handle, profile, step, ctx["audit"])
        finally:
            handle.close()
    started = time.monotonic()
    probe_receipt = None
    if probe:
        command = str(probe["command"])
        line_ending = str(probe.get("line_ending") or "crlf")
        delay = float(probe.get("delay_s", 8.0))
        attempts = int(probe.get("attempts", 1))
        retry = float(probe.get("retry_delay_s", 2.0))
        logger = next((item for chip_id, item in loggers if chip_id == probe_chip), None)
        if logger is None:
            raise BenchError(f"verify probe chip {probe_chip!r} has no log port")
        time.sleep(min(delay, max(0.0, window_s - 0.5)))
        payload = command.encode("ascii") + line_end_bytes(line_ending)
        sent = []
        for attempt in range(attempts):
            if time.monotonic() - started >= window_s:
                break
            written = logger.write(payload)
            sent.append({"at": now_bj(), "bytes_written": written})
            if attempt + 1 < attempts:
                remaining = max(0.0, window_s - (time.monotonic() - started))
                time.sleep(min(retry, remaining))
        probe_receipt = {"command": command, "port": logger.port, "line_ending": line_ending,
                         "attempts": sent}
    elapsed = time.monotonic() - started
    if elapsed < window_s:
        time.sleep(window_s - elapsed)
    for _, logger in loggers:
        logger.stop_event.set()
    time.sleep(0.8)
    captured = {chip_id: logger.snapshot() for chip_id, logger in loggers}
    lines = [line for _, logger in loggers for line in logger.lines]
    result = {"power_cycle": power, "captured": captured, "versions": parse_versions(lines),
              "asr": classify_asr(lines)}
    if probe_receipt is not None:
        result["probe"] = probe_receipt
    return result


def phase_verify(ctx: dict, chip) -> dict:
    started = now_bj()
    window = float(chip.verify.get("window_s", 40))
    probe = chip.verify.get("probe")
    captured = _capture_window(ctx, f"verify:{chip.id}", window, probe=probe, probe_chip=chip.id)
    versions = captured["versions"]
    version_key = str(chip.verify.get("version_key") or "")
    require_keys = list(chip.verify.get("require_keys") or [])
    missing_keys = [key for key in require_keys if not versions.get(key)]
    # A commissioning run measures the banner; it cannot match it yet, because
    # the value it is measuring is exactly the one still missing from the draft.
    measurement_mode = bool(ctx.get("commissioning")) and not str(chip.verify.get("expect") or "").strip()
    expectation = expectation_report(ctx, chip, versions) if version_key else None

    checks: dict[str, Any] = {
        "version_keys_present": not missing_keys,
        "missing_keys": missing_keys,
        "expected_version": (None if measurement_mode or not version_key
                             else expectation.get("match", False)),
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

    ok = (checks["version_keys_present"] and (not version_key or checks["expected_version"] is None or checks["expected_version"])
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

    pre_power = None
    if str(recover.get("pre") or "") == "power-cycle":
        ctl = open_control(profile)
        try:
            pre_power = power_cycle(ctl, profile, f"recover:{chip.id}:pre", ctx["audit"])
        finally:
            ctl.close()
    wait_before = float(recover.get("wait_before_command_s", 0.0))
    if wait_before > 0:
        time.sleep(wait_before)

    port = chip.transport[str(recover.get("port_key"))]
    baud = int(recover.get("baud"))
    serial = serial_module()
    attempts = max(1, int(recover.get("attempts", 1)))
    retry_delay = float(recover.get("retry_delay_s", 1.5))
    attempt_records: list[dict[str, Any]] = []
    ack = False
    pre = b""
    reply = b""
    sent_at = ""
    text = ""
    for attempt in range(1, attempts + 1):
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
        attempt_records.append({"attempt": attempt, "sent_at": sent_at, "pre_bytes": len(pre),
                                "reply_bytes": len(reply), "reply_text": text[:1500],
                                "reply_hex": reply[:200].hex(), "ack": ack})
        if ack or attempt == attempts:
            break
        time.sleep(retry_delay)
    post = recover.get("post")
    power = None
    if post == "power-cycle":
        ctl = open_control(profile)
        try:
            power = power_cycle(ctl, profile, f"recover:{chip.id}", ctx["audit"])
        finally:
            ctl.close()
    ok = (ack and (pre_power is None or pre_power["verdict"] == "PASS")
          and (power is None or power["verdict"] == "PASS"))
    return {"started_at": started, "chip": chip.id, "driver": driver, "port": f"{port}@{baud}",
            "command": recover["command"], "sent_at": sent_at, "pre_bytes": len(pre),
            "reply_bytes": len(reply), "reply_text": text[:1500], "reply_hex": reply[:200].hex(),
            "ack": ack, "attempts": attempts, "attempt_records": attempt_records,
            "pre_power_cycle": pre_power, "wait_before_command_s": wait_before,
            "power_cycle": power,
            "verdict": "PASS" if ok else "FAIL",
            "reason": "" if ok else "factory-mode exit acknowledgement missing"}


# ---------------------------------------------------------------- cleanup


def phase_cleanup(ctx: dict, chip) -> dict:
    """Send profile-declared pre-burn commands and keep the raw reply.

    This is deliberately a burn-profile capability, not an OTA step. The T2A/T2B
    flow clears WS63 keys 0x6013/0x6014 before a burn; an OTA-only profile
    does not declare ``cleanup`` and therefore never reaches this phase.
    """
    cfg = chip.cleanup
    port = str(chip.transport[str(cfg["port_key"])])
    baud = int(cfg["baud"])
    commands = [str(item) for item in cfg.get("commands") or []]
    post_commands = [str(item) for item in cfg.get("post_commands") or []]
    all_commands = commands + post_commands
    pre_wait = float(cfg.get("pre_wait_s", 0.0))
    gap = float(cfg.get("command_gap_s", 1.0))
    read_s = float(cfg.get("read_s", 2.0))
    log_path = Path(ctx["run_dir"]) / "serial_logs" / f"cleanup-{chip.id}.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    raw = bytearray(f"# cleanup {chip.id} {port}@{baud}\n".encode("ascii"))
    replies: dict[str, str] = {}
    sent: dict[str, bool] = {command: False for command in all_commands}
    error = ""
    started = now_bj()
    try:
        serial = serial_module()
        handle = serial.Serial(port, baud, timeout=0.2, write_timeout=2)
        try:
            handle.reset_input_buffer()
            if pre_wait > 0:
                time.sleep(pre_wait)
            for command in all_commands:
                raw += (command + "\r\n").encode("ascii")
                handle.write((command + "\r\n").encode("ascii"))
                handle.flush()
                sent[command] = True
                time.sleep(gap)
                chunk, deadline = b"", time.monotonic() + read_s
                while time.monotonic() < deadline:
                    part = handle.read(8192)
                    if part:
                        chunk += part
                raw += chunk
                replies[command] = chunk.decode("utf-8", "replace")
        finally:
            handle.close()
    except Exception as exc:  # noqa: BLE001 - serial failures become a step verdict
        error = f"{type(exc).__name__}: {exc}"
    log_path.write_bytes(bytes(raw))
    text = "\n".join(replies.values())
    checks = {"commands_sent": not error and all(sent.get(command) for command in all_commands)}
    ack_tokens = [str(item) for item in cfg.get("ack_tokens") or []]
    if ack_tokens:
        checks["ack_tokens"] = all(token in text for token in ack_tokens)
    ok = all(checks.values())
    return {
        "started_at": started, "chip": chip.id, "driver": "cleanup",
        "port": f"{port}@{baud}", "commands": commands, "post_commands": post_commands,
        "sent": sent, "replies": replies, "raw_log": str(log_path), "raw_bytes": len(raw),
        "ack_tokens": ack_tokens, "checks": checks, "error": error,
        "verdict": "PASS" if ok else "FAIL",
        "reason": "" if ok else (error or "cleanup commands were not sent or ack tokens are missing"),
    }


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
    write_text_nl(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    return payload
