"""Automated GPU interrupt-affinity benchmark with repeatable PresentMon captures.

The runner tests every selected logical processor individually, then each SMT sibling
pair. Registry state is journaled before changes and restored in a finally block.
PresentMon is required; xperf ETW DPC/ISR tracing is optional.
"""
from __future__ import annotations

import csv
import datetime as dt
import json
import logging
import math
import os
import re
import subprocess
import time
import winreg
from dataclasses import asdict, dataclass
from pathlib import Path
from statistics import median
from typing import Any, Callable, Iterable

import game_capture
from config import Api
from framerate import Fps

LOG = logging.getLogger("BENCHMARK")
VALUE_NAMES = ("DevicePolicy", "AssignmentSetOverride")
GPU_MODULES = {
    "nvlddmkm.sys",
    "dxgkrnl.sys",
    "dxgmms2.sys",
    "dxgmms1.sys",
    "watchdog.sys",
    "basicdisplay.sys",
}


@dataclass(frozen=True)
class Candidate:
    candidate_id: str
    kind: str
    processors: tuple[int, ...]
    group: int
    core_index: int | None

    @property
    def label(self) -> str:
        return "+".join(f"LP{cpu}" for cpu in self.processors)


def build_candidates(
    cpu_sets: list[dict[str, Any]],
    selected_cpus: Iterable[int] | None = None,
    include_smt_pairs: bool = True,
) -> list[Candidate]:
    """Build singles first, followed by two-thread SMT sibling pairs.

    Interrupt affinity's registry KAFFINITY mask is group-relative. This runner
    intentionally supports one processor group (the user's 12-thread CPU is group 0).
    """
    if not cpu_sets:
        raise ValueError("Windows returned no CPU Set topology.")

    records: dict[tuple[int, int], dict[str, Any]] = {}
    for item in cpu_sets:
        group = int(item["group"])
        lp = int(item["logical_processor_index"])
        records[(group, lp)] = item

    groups = {group for group, _ in records}
    if groups != {0}:
        raise ValueError(
            "This benchmark build supports processor group 0 only; "
            f"detected groups: {sorted(groups)}."
        )

    all_lps = sorted(lp for group, lp in records)
    if not all_lps:
        raise ValueError("No active logical processors were discovered.")
    if any(lp < 0 or lp >= 64 for lp in all_lps):
        raise ValueError("The KAFFINITY mask can represent only LP0-LP63 in one group.")

    selected = set(all_lps if selected_cpus is None else (int(x) for x in selected_cpus))
    unknown = selected.difference(all_lps)
    if unknown:
        raise ValueError(f"Selected logical processors are not active: {sorted(unknown)}")
    if not selected:
        raise ValueError("The CPU selection is empty.")

    candidates: list[Candidate] = []
    for lp in sorted(selected):
        item = records[(0, lp)]
        candidates.append(
            Candidate(
                candidate_id=f"LP{lp:02d}",
                kind="single",
                processors=(lp,),
                group=0,
                core_index=int(item["core_index"]),
            )
        )

    if include_smt_pairs:
        by_core: dict[tuple[int, int], list[int]] = {}
        for (group, lp), item in records.items():
            by_core.setdefault((group, int(item["core_index"])), []).append(lp)

        for (group, core_index), siblings in sorted(
            by_core.items(), key=lambda entry: (entry[0][0], min(entry[1]))
        ):
            siblings = sorted(set(siblings))
            if len(siblings) != 2:
                LOG.warning(
                    "Skipping SMT pair for group %d core %d: expected 2 LPs, found %s",
                    group, core_index, siblings,
                )
                continue
            if not set(siblings).issubset(selected):
                continue
            a, b = siblings
            candidates.append(
                Candidate(
                    candidate_id=f"LP{a:02d}+LP{b:02d}",
                    kind="smt_pair",
                    processors=(a, b),
                    group=group,
                    core_index=core_index,
                )
            )
    return candidates


def affinity_mask(processors: Iterable[int]) -> tuple[int, bytes]:
    cpus = sorted(set(int(cpu) for cpu in processors))
    if not cpus:
        raise ValueError("At least one logical processor must be selected.")
    if any(cpu < 0 or cpu >= 64 for cpu in cpus):
        raise ValueError("Affinity mask supports LP0-LP63 in one processor group.")
    mask = sum(1 << cpu for cpu in cpus)
    encoded = mask.to_bytes(max(1, (mask.bit_length() + 7) // 8), "little")
    return mask, encoded


def _registry_path(hwid: str) -> str:
    return (
        "SYSTEM\\CurrentControlSet\\Enum\\"
        + hwid
        + "\\Device Parameters\\Interrupt Management\\Affinity Policy"
    )


def _encode_registry_data(value: Any, value_type: int) -> Any:
    if value_type == winreg.REG_BINARY:
        return {"hex": bytes(value).hex()}
    if value_type == winreg.REG_MULTI_SZ:
        return {"items": list(value)}
    if value_type in (winreg.REG_SZ, winreg.REG_EXPAND_SZ):
        return {"text": str(value)}
    if value_type == getattr(winreg, "REG_DWORD_BIG_ENDIAN", -999):
        return {"integer": int(value)}
    return {"integer": int(value)}


def _decode_registry_data(payload: dict[str, Any], value_type: int) -> Any:
    if value_type == winreg.REG_BINARY:
        return bytes.fromhex(payload["hex"])
    if value_type == winreg.REG_MULTI_SZ:
        return list(payload["items"])
    if value_type in (winreg.REG_SZ, winreg.REG_EXPAND_SZ):
        return str(payload["text"])
    return int(payload["integer"])


def snapshot_affinity(hwids: Iterable[str]) -> dict[str, Any]:
    devices: list[dict[str, Any]] = []
    for hwid in hwids:
        path = _registry_path(hwid)
        values: dict[str, Any] = {}
        try:
            key = winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE,
                path,
                0,
                winreg.KEY_READ | winreg.KEY_WOW64_64KEY,
            )
        except FileNotFoundError:
            key_exists = False
        else:
            key_exists = True
            try:
                for name in VALUE_NAMES:
                    try:
                        value, value_type = winreg.QueryValueEx(key, name)
                    except FileNotFoundError:
                        continue
                    values[name] = {
                        "type": int(value_type),
                        "data": _encode_registry_data(value, value_type),
                    }
            finally:
                winreg.CloseKey(key)
        devices.append(
            {
                "hwid": hwid,
                "registry_path": path,
                "key_existed": key_exists,
                "values": values,
            }
        )
    return {
        "schema_version": 1,
        "captured_local": dt.datetime.now().astimezone().isoformat(),
        "registry_view": "64-bit",
        "devices": devices,
    }


def _atomic_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8", newline="\n") as file:
        json.dump(payload, file, indent=2, ensure_ascii=False)
        file.write("\n")
        file.flush()
        os.fsync(file.fileno())
    os.replace(temporary, path)


def write_affinity_journal(
    path: Path,
    snapshot: dict[str, Any],
    status: str,
    error: str | None = None,
) -> None:
    payload = dict(snapshot)
    payload["restore_status"] = status
    payload["updated_local"] = dt.datetime.now().astimezone().isoformat()
    if error:
        payload["restore_error"] = error
    else:
        payload.pop("restore_error", None)
    _atomic_json(path, payload)


def restore_affinity(
    snapshot: dict[str, Any],
    restart_driver: Callable[[str], int],
) -> None:
    """Restore only the two values modified by the benchmark, preserving all others."""
    errors: list[str] = []
    hwids: list[str] = []

    for device in snapshot["devices"]:
        hwid = str(device["hwid"])
        path = str(device["registry_path"])
        hwids.append(hwid)
        key = None
        try:
            try:
                key = winreg.OpenKey(
                    winreg.HKEY_LOCAL_MACHINE,
                    path,
                    0,
                    winreg.KEY_SET_VALUE | winreg.KEY_QUERY_VALUE | winreg.KEY_WOW64_64KEY,
                )
            except FileNotFoundError:
                if device["key_existed"] or device["values"]:
                    key = winreg.CreateKeyEx(
                        winreg.HKEY_LOCAL_MACHINE,
                        path,
                        0,
                        winreg.KEY_SET_VALUE | winreg.KEY_QUERY_VALUE | winreg.KEY_WOW64_64KEY,
                    )
                else:
                    continue

            for name in VALUE_NAMES:
                try:
                    winreg.DeleteValue(key, name)
                except FileNotFoundError:
                    pass

            for name, saved in device["values"].items():
                value_type = int(saved["type"])
                value = _decode_registry_data(saved["data"], value_type)
                winreg.SetValueEx(key, name, 0, value_type, value)

            remaining_subkeys, remaining_values, _ = winreg.QueryInfoKey(key)
            winreg.CloseKey(key)
            key = None

            if (
                not device["key_existed"]
                and remaining_subkeys == 0
                and remaining_values == 0
            ):
                try:
                    winreg.DeleteKeyEx(
                        winreg.HKEY_LOCAL_MACHINE,
                        path,
                        winreg.KEY_WOW64_64KEY,
                        0,
                    )
                except FileNotFoundError:
                    pass
        except Exception as exc:
            errors.append(f"{hwid}: registry restore failed: {exc}")
        finally:
            if key is not None:
                winreg.CloseKey(key)

    # Restart devices even if one registry restore failed, to avoid leaving another
    # adapter in a stale state. The original registry values have already been restored.
    for hwid in hwids:
        try:
            if restart_driver(hwid) != 0:
                errors.append(f"{hwid}: GPU driver restart failed during restore")
        except Exception as exc:
            errors.append(f"{hwid}: GPU driver restart raised: {exc}")

    if errors:
        raise RuntimeError("; ".join(errors))


def apply_affinity(
    hwids: Iterable[str],
    processors: Iterable[int],
    restart_driver: Callable[[str], int],
) -> None:
    mask, encoded = affinity_mask(processors)
    ids = list(hwids)
    for hwid in ids:
        path = _registry_path(hwid)
        with winreg.CreateKeyEx(
            winreg.HKEY_LOCAL_MACHINE,
            path,
            0,
            winreg.KEY_SET_VALUE | winreg.KEY_WOW64_64KEY,
        ) as key:
            winreg.SetValueEx(key, "DevicePolicy", 0, winreg.REG_DWORD, 4)
            winreg.SetValueEx(
                key,
                "AssignmentSetOverride",
                0,
                winreg.REG_BINARY,
                encoded,
            )
        LOG.info("Applied affinity mask 0x%X to %s", mask, hwid)

    for hwid in ids:
        if restart_driver(hwid) != 0:
            raise RuntimeError(f"Failed to restart GPU driver for {hwid}")


def find_pending_backups(captures_root: Path) -> list[Path]:
    pending: list[Path] = []
    if not captures_root.exists():
        return pending
    for path in captures_root.glob("AutoGpuAffinity-*/affinity-backup.json"):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if payload.get("restore_status") == "pending":
            pending.append(path)
    return sorted(pending, key=lambda item: item.stat().st_mtime, reverse=True)


def recover_pending_backup(
    backup_path: Path,
    restart_driver: Callable[[str], int],
) -> None:
    payload = json.loads(backup_path.read_text(encoding="utf-8"))
    restore_affinity(payload, restart_driver)
    write_affinity_journal(backup_path, payload, "restored")


def check_xperf_idle(xperf_path: Path) -> None:
    result = subprocess.run(
        [str(xperf_path), "-loggers"],
        capture_output=True,
        text=True,
        errors="replace",
        timeout=30,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(
            "Unable to enumerate ETW loggers; refusing to risk stopping another trace. "
            + (result.stderr or result.stdout).strip()
        )
    output = (result.stdout or "") + "\n" + (result.stderr or "")
    active_kernel = re.search(
        r"Logger\s+Name\s*:\s*(NT Kernel Logger|Circular Kernel Context Logger)",
        output,
        flags=re.IGNORECASE,
    )
    if active_kernel:
        raise RuntimeError(
            f"{active_kernel.group(1)} is already active. Stop the existing kernel trace "
            "manually before starting Benchmark Lab; the program will not stop another tool's trace."
        )


def _run_command(
    command: list[str],
    *,
    timeout: int = 60,
    stdout_path: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    if stdout_path is None:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
            check=False,
        )
    else:
        stdout_path.parent.mkdir(parents=True, exist_ok=True)
        with stdout_path.open("w", encoding="utf-8", errors="replace") as stream:
            result = subprocess.run(
                command,
                stdout=stream,
                stderr=subprocess.PIPE,
                text=True,
                errors="replace",
                timeout=timeout,
                check=False,
            )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise RuntimeError(
            f"Command failed with exit code {result.returncode}: {' '.join(command)}"
            + (f"\n{detail}" if detail else "")
        )
    return result


def _start_etw(xperf_path: Path, run_dir: Path) -> None:
    # Fixed buffer pool makes capacity consistent across all candidate captures.
    # 64 x 256-KB buffers reserve 16 MB for the kernel trace.
    _run_command(
        [
            str(xperf_path), "-on", "base+interrupt+dpc",
            "-BufferSize", "256",
            "-MinBuffers", "64",
            "-MaxBuffers", "64",
        ],
        timeout=30,
        stdout_path=run_dir / "xperf-start.txt",
    )


def _stop_etw(xperf_path: Path, etl_path: Path, run_dir: Path) -> None:
    try:
        _run_command(
            [str(xperf_path), "-d", str(etl_path)],
            timeout=120,
            stdout_path=run_dir / "xperf-stop.txt",
        )
    except Exception:
        # We started this kernel trace, so a fallback stop is safe for this session.
        try:
            subprocess.run(
                [str(xperf_path), "-stop"],
                capture_output=True,
                text=True,
                errors="replace",
                timeout=30,
                check=False,
            )
        finally:
            raise


def _parse_usage_table(section: str) -> dict[str, Any]:
    cpu_ids = sorted(
        {int(value) for value in re.findall(r"CPU\s+(\d+)\s+Usage", section, re.IGNORECASE)}
    )
    module_usage: dict[str, dict[str, int]] = {}
    if not cpu_ids:
        return {"cpu_ids": [], "module_usage_us": {}, "per_cpu_us": {}}

    expected = len(cpu_ids)
    for line in section.splitlines():
        # Current xperf versions use comma-separated CPU cells. Some older WPT
        # builds emit the same cells as whitespace-separated columns.
        if "," in line:
            fields = line.split(",")
            if len(fields) != expected + 1:
                continue
            raw_cpu_cells = fields[:-1]
            raw_module = fields[-1]
        else:
            tokens = line.split()
            if len(tokens) != expected * 2 + 1:
                continue
            raw_cpu_cells = [
                " ".join(tokens[index:index + 2])
                for index in range(0, expected * 2, 2)
            ]
            raw_module = tokens[-1]

        # xperf may quote module labels (notably "Unknown").
        module = raw_module.strip().strip('"').strip("'").strip()
        module = module.replace("/", "\\").rsplit("\\", 1)[-1]
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", module):
            continue
        cpu_values: dict[str, int] = {}
        valid = True
        for cpu, field in zip(cpu_ids, raw_cpu_cells):
            match = re.fullmatch(r"\s*(\d+)\s+([0-9]+(?:\.[0-9]+)?)\s*", field)
            if not match:
                valid = False
                break
            cpu_values[str(cpu)] = int(match.group(1))
        if valid:
            module_usage[module] = cpu_values

    per_cpu = {str(cpu): 0 for cpu in cpu_ids}
    for values in module_usage.values():
        for cpu, usec in values.items():
            per_cpu[cpu] += usec
    return {
        "cpu_ids": cpu_ids,
        "module_usage_us": module_usage,
        "per_cpu_us": per_cpu,
    }


def _parse_histogram(section: str) -> dict[str, Any]:
    bins: list[dict[str, float | int]] = []
    pattern = re.compile(
        r"Elapsed Time,\s*>\s*(\d+)\s*usecs\s*AND\s*<=\s*(\d+)\s*usecs,\s*([\d,]+),\s*or\s*([\d.]+)%",
        re.IGNORECASE,
    )
    for line in section.splitlines():
        match = pattern.search(line)
        if match:
            bins.append(
                {
                    "lower_us": int(match.group(1)),
                    "upper_us": int(match.group(2)),
                    "count": int(match.group(3).replace(",", "")),
                    "percent": float(match.group(4)),
                }
            )
        elif bins and re.search(r"Total\s*=\s*\d+\s+for module", line, re.IGNORECASE):
            break
    return {"bins": bins}


def _bucket_upper_for_percentile(bins: list[dict[str, Any]], percentile: float) -> int | None:
    total = sum(int(item["count"]) for item in bins)
    if total <= 0:
        return None
    target = math.ceil(total * percentile / 100.0)
    accumulated = 0
    for item in bins:
        accumulated += int(item["count"])
        if accumulated >= target:
            return int(item["upper_us"])
    return int(bins[-1]["upper_us"]) if bins else None


def parse_kernel_logger_stats(output: str) -> dict[str, int | None]:
    """Parse NT Kernel Logger buffer counters from xperf -loggers output."""
    blocks = re.split(r"(?=Logger\s+Name\s*:)", output, flags=re.IGNORECASE)
    block = next(
        (
            item for item in blocks
            if re.search(
                r"Logger\s+Name\s*:\s*(?:NT Kernel Logger|Circular Kernel Context Logger)",
                item,
                flags=re.IGNORECASE,
            )
        ),
        "",
    )
    if not block:
        return {}

    def read(label: str) -> int | None:
        match = re.search(
            rf"(?m)^\s*{label}\s*:\s*([\d,]+)",
            block,
            flags=re.IGNORECASE,
        )
        return int(match.group(1).replace(",", "")) if match else None

    return {
        "buffer_size_kb": read("Buffer Size"),
        "minimum_buffers": read("Minimum Buffers"),
        "maximum_buffers": read("Maximum Buffers"),
        "number_buffers": read("Number of Buffers"),
        "free_buffers": read("Free Buffers"),
        "buffers_written": read("Buffers Written"),
        "events_lost": read("Events Lost"),
        "log_buffers_lost": read("Log Buffers Lost"),
        "real_time_buffers_lost": read("Real Time Buffers Lost"),
    }


def query_kernel_logger_stats(xperf_path: Path, output_path: Path) -> dict[str, int | None]:
    result = _run_command([str(xperf_path), "-loggers"], timeout=30)
    output = (result.stdout or "") + "\n" + (result.stderr or "")
    output_path.write_text(output, encoding="utf-8", errors="replace")
    stats = parse_kernel_logger_stats(output)
    if not stats:
        LOG.warning("Could not parse NT Kernel Logger counters from xperf -loggers output.")
    return stats


def _parse_lost_counter(report_text: str, patterns: tuple[str, ...]) -> int | None:
    for pattern in patterns:
        match = re.search(
            pattern + r"\s*[:=]?\s*([\d,]+)",
            report_text,
            flags=re.IGNORECASE,
        )
        if match:
            return int(match.group(1).replace(",", ""))
    return None


def _parse_event_count(section: str) -> int | None:
    match = re.search(r"(?m)^\s*Total\s*=\s*([\d,]+)\s*$", section)
    return int(match.group(1).replace(",", "")) if match else None


def _parse_etw_kind(section: str) -> dict[str, Any]:
    table = _parse_usage_table(section)
    count = _parse_event_count(section)
    histogram = _parse_histogram(section)
    module_usage = table["module_usage_us"]
    total_us = sum(sum(values.values()) for values in module_usage.values())
    gpu_modules = {
        module: values
        for module, values in module_usage.items()
        if module.casefold() in GPU_MODULES
    }
    gpu_us = sum(sum(values.values()) for values in gpu_modules.values())
    gpu_per_cpu = {cpu: 0 for cpu in table["per_cpu_us"]}
    for values in gpu_modules.values():
        for cpu, usec in values.items():
            gpu_per_cpu[cpu] = gpu_per_cpu.get(cpu, 0) + usec
    mean_us = (total_us / count) if count else None
    bins = histogram["bins"]
    return {
        "event_count": count,
        "total_execution_us": total_us,
        "mean_execution_us": mean_us,
        "p95_bucket_upper_us": _bucket_upper_for_percentile(bins, 95),
        "p99_bucket_upper_us": _bucket_upper_for_percentile(bins, 99),
        "max_nonempty_bucket_upper_us": (
            max((int(item["upper_us"]) for item in bins if int(item["count"]) > 0), default=None)
        ),
        "gpu_module_execution_us": gpu_us,
        "gpu_per_cpu_execution_us": gpu_per_cpu,
        "per_cpu_execution_us": table["per_cpu_us"],
        "module_execution_us": module_usage,
        "duration_histogram": bins,
    }


def parse_dpcisr_report(report_text: str) -> dict[str, Any]:
    """Parse documented xperf -a dpcisr text tables; preserve raw reports regardless."""
    dpc_match = re.search(
        r"DPC\s+Info(.*?)(?=Interrupt\s+Info|$)",
        report_text,
        flags=re.IGNORECASE | re.DOTALL,
    )
    isr_match = re.search(
        r"Interrupt\s+Info(.*?)(?=Summary\s+Info|$)",
        report_text,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if not dpc_match and not isr_match:
        raise ValueError("xperf report does not contain recognizable DPC Info / Interrupt Info sections.")
    dpc = _parse_etw_kind(dpc_match.group(1)) if dpc_match else {}
    isr = _parse_etw_kind(isr_match.group(1)) if isr_match else {}
    return {"dpc": dpc, "isr": isr}


def _parse_float(value: Any) -> float | None:
    try:
        result = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def analyze_presentmon_csv(path: Path) -> dict[str, Any]:
    frametimes: list[float] = []
    display_times: list[float] = []
    dropped_count = 0
    with path.open("r", encoding="utf-8-sig", newline="") as file:
        reader = csv.DictReader(file)
        for row in reader:
            values = {
                str(key).lstrip("\ufeff").casefold(): value
                for key, value in row.items()
                if key is not None
            }
            present = _parse_float(values.get("msbetweenpresents"))
            if present is not None and present > 0:
                frametimes.append(present)

            display = _parse_float(values.get("msbetweendisplaychange"))
            if display is not None and display > 0:
                display_times.append(display)

            dropped = str(values.get("dropped", "")).strip().casefold()
            if dropped in {"1", "true", "yes"}:
                dropped_count += 1

    if not frametimes:
        raise ValueError(f"No valid msBetweenPresents values found in {path}")

    fps = Fps(frametimes)
    ordered = sorted(frametimes)

    def percentile(values: list[float], value: float) -> float | None:
        if not values:
            return None
        index = max(0, math.ceil(len(values) * value / 100.0) - 1)
        return values[min(index, len(values) - 1)]

    displayed_fps = None
    if display_times:
        displayed_fps = 1000.0 / (sum(display_times) / len(display_times))

    return {
        "frame_events": len(frametimes),
        "average_present_fps": fps.average(),
        "p95_present_frametime_ms": percentile(ordered, 95),
        "p99_present_frametime_ms": percentile(ordered, 99),
        "p999_present_frametime_ms": percentile(ordered, 99.9),
        "one_percent_low_fps": fps.lows(1),
        "zero_point_one_percent_low_fps": fps.lows(0.1),
        "display_change_events": len(display_times),
        "average_display_change_fps": displayed_fps,
        "dropped_present_events": dropped_count,
    }


def _median_value(items: list[dict[str, Any]], key: str) -> float | None:
    values = [
        float(item[key])
        for item in items
        if item.get(key) is not None and math.isfinite(float(item[key]))
    ]
    return float(median(values)) if values else None


def _write_summary(session_dir: Path, run_records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for record in run_records:
        grouped.setdefault(record["candidate_id"], []).append(record)

    summary: list[dict[str, Any]] = []
    for candidate_id, items in grouped.items():
        first = items[0]
        row: dict[str, Any] = {
            "candidate_id": candidate_id,
            "kind": first["kind"],
            "processors": first["processors"],
            "runs_completed": len(items),
            "etw_enabled": bool(first.get("etw_enabled", False)),
            "all_etw_reports_parsed": (
                all(
                    str(item.get("etw_parse_status", "")).startswith("parsed")
                    for item in items
                )
                if first.get("etw_enabled", False) else None
            ),
            "all_trace_loss_counters_known": (
                all(bool(item.get("trace_loss_known")) for item in items)
                if first.get("etw_enabled", False) else None
            ),
            "any_etw_trace_loss_detected": (
                any(bool(item.get("trace_loss_detected")) for item in items)
                if first.get("etw_enabled", False) else None
            ),
        }
        metric_keys = (
            "average_present_fps",
            "p95_present_frametime_ms",
            "p99_present_frametime_ms",
            "p999_present_frametime_ms",
            "one_percent_low_fps",
            "zero_point_one_percent_low_fps",
            "average_display_change_fps",
            "dpc_event_count",
            "dpc_total_execution_us",
            "dpc_mean_execution_us",
            "dpc_p95_bucket_upper_us",
            "dpc_p99_bucket_upper_us",
            "dpc_max_bucket_upper_us",
            "dpc_gpu_module_execution_us",
            "isr_event_count",
            "isr_total_execution_us",
            "isr_mean_execution_us",
            "isr_p95_bucket_upper_us",
            "isr_p99_bucket_upper_us",
            "isr_max_bucket_upper_us",
            "isr_gpu_module_execution_us",
            "trace_lost_events",
            "trace_lost_buffers",
            "trace_realtime_lost_buffers",
        )
        for key in metric_keys:
            values = [item.get(key) for item in items]
            row[f"median_{key}"] = _median_value(items, key)
            row[f"min_{key}"] = min(
                (float(value) for value in values if value is not None),
                default=None,
            )
            row[f"max_{key}"] = max(
                (float(value) for value in values if value is not None),
                default=None,
            )
        for kind in ("dpc", "isr"):
            for prefix in ("", "gpu_"):
                map_key = f"{kind}_{prefix}per_cpu_execution_us"
                lp_ids = sorted({
                    int(lp)
                    for item in items
                    for lp in (item.get(map_key) or {}).keys()
                })
                for lp in lp_ids:
                    per_run_values = [
                        (item.get(map_key) or {}).get(str(lp))
                        for item in items
                    ]
                    numeric = [float(value) for value in per_run_values if value is not None]
                    row[f"median_{kind}_{prefix}lp{lp}_execution_us"] = (
                        float(median(numeric)) if numeric else None
                    )
        summary.append(row)

    summary_path = session_dir / "summary.json"
    _atomic_json(
        summary_path,
        {
            "generated_local": dt.datetime.now().astimezone().isoformat(),
            "etw_enabled": any(bool(item.get("etw_enabled")) for item in run_records),
            "note": (
                "DPC/ISR values are execution durations from xperf ETW. "
                "The dpcisr action does not measure time waiting in the DPC queue. "
                "P95/P99 are histogram bucket upper bounds, not exact event percentiles."
                if any(bool(item.get("etw_enabled")) for item in run_records)
                else "PresentMon-only run: DPC/ISR and ETW trace-loss metrics were not collected; blank DPC/ISR fields are unavailable measurements, not zero."
            ),
            "candidates": summary,
            "runs": run_records,
        },
    )
    csv_path = session_dir / "summary.csv"
    flat_rows: list[dict[str, Any]] = []
    for row in summary:
        flat = {key: value for key, value in row.items() if key != "processors"}
        flat["processors"] = "+".join(str(cpu) for cpu in row["processors"])
        flat_rows.append(flat)
    if flat_rows:
        with csv_path.open("w", encoding="utf-8-sig", newline="") as file:
            writer = csv.DictWriter(file, fieldnames=list(flat_rows[0].keys()))
            writer.writeheader()
            writer.writerows(flat_rows)
    return summary


def _terminate_process(process: subprocess.Popen[Any] | None) -> None:
    if process is None or process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=10)


def run_affinity_benchmark(
    cfg: Any,
    hwids_gpu: list[str],
    program_dir: Path,
    presentmon_binary: str,
    restart_driver: Callable[[str], int],
    start_afterburner: Callable[[str, int], None],
) -> int:
    if cfg.settings.sync_driver_affinity:
        raise RuntimeError(
            "Benchmark Lab requires sync_driver_affinity=false so the test process remains unrestricted."
        )
    etw_enabled = bool(cfg.xperf.enabled)
    xperf_path = Path(cfg.xperf.location) if etw_enabled else None
    if etw_enabled and (xperf_path is None or not xperf_path.is_file()):
        raise FileNotFoundError(f"xperf.exe not found: {cfg.xperf.location}")
    presentmon_path = program_dir / "bin" / "PresentMon" / presentmon_binary
    if not presentmon_path.is_file():
        raise FileNotFoundError(f"PresentMon executable not found: {presentmon_path}")
    if not hwids_gpu:
        raise RuntimeError("No GPU PnP device IDs were discovered.")

    # Only inspect/claim the NT Kernel Logger when optional ETW collection is enabled.
    # PresentMon-only mode never starts, queries, or stops an ETW session.
    if etw_enabled:
        assert xperf_path is not None
        check_xperf_idle(xperf_path)

    captures_root = program_dir / "captures"
    pending = find_pending_backups(captures_root)
    if pending:
        print("\n[RECOVERY] An earlier run left an affinity backup marked pending:")
        for path in pending:
            print(f"  {path}")
        if len(pending) > 1:
            raise RuntimeError(
                "Multiple pending affinity backups were found. Restore them manually one at a time; refusing to guess."
            )
        answer = input("Restore the saved GPU affinity now before continuing? [Y/n]: ").strip().casefold()
        if answer not in {"", "y", "yes"}:
            raise RuntimeError("Benchmark aborted; pending GPU affinity recovery was declined.")
        recover_pending_backup(pending[0], restart_driver)
        print("[RECOVERY] Saved GPU affinity settings restored.")

    cpu_sets = game_capture.query_system_cpu_sets()
    selected = cfg.settings.custom_cpus or None
    candidates = build_candidates(
        cpu_sets,
        selected_cpus=selected,
        include_smt_pairs=cfg.settings.include_smt_pairs,
    )
    if not candidates:
        raise RuntimeError("No benchmark candidates were built from the Windows CPU topology.")

    subject_paths = {
        Api.LIBLAVA: program_dir / "bin" / "liblava" / "lava-triangle.exe",
        Api.D3D9: program_dir / "bin" / "D3D9-benchmark.exe",
    }
    subject = subject_paths[cfg.settings.api]
    if not subject.is_file():
        raise FileNotFoundError(f"Benchmark executable not found: {subject}")

    subject_args: list[str] = []
    if cfg.settings.api == Api.LIBLAVA:
        subject_args = [
            f"--fullscreen={int(cfg.liblava.fullscreen)}",
            f"--width={cfg.liblava.x_resolution}",
            f"--height={cfg.liblava.y_resolution}",
            f"--fps_cap={cfg.liblava.fps_cap}",
            f"--triple_buffering={int(cfg.liblava.triple_buffering)}",
        ]

    session_stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    session_dir = captures_root / f"AutoGpuAffinity-{session_stamp}"
    session_dir.mkdir(parents=True, exist_ok=False)
    backup_path = session_dir / "affinity-backup.json"
    snapshot = snapshot_affinity(hwids_gpu)
    write_affinity_journal(backup_path, snapshot, "pending")

    manifest: dict[str, Any] = {
        "schema_version": 1,
        "created_local": dt.datetime.now().astimezone().isoformat(),
        "status": "running",
        "gpu_device_ids": hwids_gpu,
        "topology": cpu_sets,
        "configuration": {
            "warmup_seconds": cfg.settings.cache_duration,
            "measurement_seconds": cfg.settings.benchmark_duration,
            "repeats_per_candidate": cfg.settings.benchmark_repeats,
            "include_smt_pairs": cfg.settings.include_smt_pairs,
            "sync_driver_affinity": False,
            "collection_mode": "presentmon+etw" if etw_enabled else "presentmon-only",
            "xperf": str(xperf_path) if xperf_path is not None else None,
            "save_etls": bool(cfg.xperf.save_etls) if etw_enabled else False,
            "xperf_buffer_size_kb": 256 if etw_enabled else None,
            "xperf_min_buffers": 64 if etw_enabled else None,
            "xperf_max_buffers": 64 if etw_enabled else None,
            "subject": str(subject),
            "subject_args": subject_args,
        },
        "candidates": [asdict(candidate) for candidate in candidates],
        "affinity_backup": str(backup_path),
        "note": (
            "DPC/ISR values are execution durations. Queue-wait latency is not "
            "measured by the xperf dpcisr summary."
            if etw_enabled
            else "PresentMon-only mode. DPC/ISR, ETW traces, and ETW loss counters are not collected."
        ),
    }
    _atomic_json(session_dir / "manifest.json", manifest)

    run_records: list[dict[str, Any]] = []
    active_trace = False
    active_etl_path: Path | None = None
    active_run_dir: Path | None = None
    benchmark_process: subprocess.Popen[Any] | None = None
    primary_error: Exception | None = None
    restore_error: Exception | None = None

    total_runs = len(candidates) * int(cfg.settings.benchmark_repeats)
    estimated_seconds = (
        len(candidates) * (int(cfg.settings.cache_duration) + 4)
        + total_runs * int(cfg.settings.benchmark_duration)
    )
    print(f"\nBenchmark Lab session: {session_dir}")
    print(f"GPU devices: {len(hwids_gpu)}")
    print(f"Candidates: {len(candidates)} (all singles first, then SMT pairs)")
    print(
        f"Per candidate: {cfg.settings.benchmark_repeats} x "
        f"{cfg.settings.benchmark_duration}s; warm-up {cfg.settings.cache_duration}s"
    )
    mode_label = "PresentMon + xperf DPC/ISR" if etw_enabled else "PresentMon-only"
    print(f"{mode_label} captures: {total_runs}")
    print(f"Estimated minimum time excluding extra tool/driver overhead: {dt.timedelta(seconds=estimated_seconds)}")
    print("The benchmark process remains unrestricted by CPU affinity (sync_driver_affinity=false).")
    print(f"Registry backup: {backup_path}")
    if not etw_enabled:
        print("ETW is disabled: no Xperf executable or Windows Performance Toolkit is required.")
    if not cfg.settings.skip_confirmation:
        print("Press Enter to begin; Ctrl+C attempts trace cleanup (when enabled) and affinity restoration.")
        try:
            input()
        except KeyboardInterrupt:
            write_affinity_journal(backup_path, snapshot, "not_started")
            manifest["status"] = "cancelled_before_start"
            manifest["affinity_restore_status"] = "not_modified"
            manifest["finished_local"] = dt.datetime.now().astimezone().isoformat()
            _atomic_json(session_dir / "manifest.json", manifest)
            print("\nBenchmark cancelled before any affinity change.")
            return 130
        except EOFError:
            write_affinity_journal(backup_path, snapshot, "not_started")
            manifest["status"] = "cancelled_no_interactive_console"
            manifest["affinity_restore_status"] = "not_modified"
            manifest["finished_local"] = dt.datetime.now().astimezone().isoformat()
            _atomic_json(session_dir / "manifest.json", manifest)
            LOG.error("No interactive console is available. Set skip_confirmation=true to run unattended.")
            return 2
    else:
        print("Confirmation prompt disabled; starting Benchmark Lab.")

    affinity_changes_started = False
    try:
        for index, candidate in enumerate(candidates, start=1):
            print(
                f"\n[{index}/{len(candidates)}] {candidate.candidate_id}: "
                f"{candidate.label} ({candidate.kind})"
            )
            affinity_changes_started = True
            apply_affinity(hwids_gpu, candidate.processors, restart_driver)

            if cfg.msi_afterburner.profile > 0:
                start_afterburner(cfg.msi_afterburner.location, cfg.msi_afterburner.profile)

            benchmark_process = subprocess.Popen(
                [str(subject), *subject_args],
                cwd=str(program_dir),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
            )
            time.sleep(1)
            if benchmark_process.poll() is not None:
                raise RuntimeError(
                    f"{subject.name} exited during startup with code {benchmark_process.returncode}."
                )
            time.sleep(max(0, int(cfg.settings.cache_duration) - 1))

            for repeat in range(1, int(cfg.settings.benchmark_repeats) + 1):
                if benchmark_process.poll() is not None:
                    raise RuntimeError(f"{subject.name} exited before {candidate.candidate_id} run {repeat}.")
                run_dir = session_dir / candidate.candidate_id / f"run-{repeat:02d}"
                run_dir.mkdir(parents=True, exist_ok=False)
                csv_path = run_dir / "presentmon.csv"
                etl_path = run_dir / "kernel.etl"
                report_path = run_dir / "dpcisr.txt"
                pm_stderr = run_dir / "presentmon-stderr.txt"
                active_run_dir = run_dir
                active_etl_path = etl_path

                print(
                    f"  Run {repeat}/{cfg.settings.benchmark_repeats}: "
                    f"{cfg.settings.benchmark_duration}s PresentMon + ETW"
                )
                _start_etw(xperf_path, run_dir)
                active_trace = True

                pm_command = [
                    str(presentmon_path),
                    "-no_top",
                    "-timed",
                    str(cfg.settings.benchmark_duration),
                    "-process_name",
                    subject.name,
                    "-output_file",
                    str(csv_path),
                    "-terminate_after_timed",
                    "-session_name",
                    f"AGAB_{session_stamp.replace('-', '')}_{index:02d}_{repeat:02d}",
                ]
                with pm_stderr.open("w", encoding="utf-8", errors="replace") as error_file:
                    pm_result = subprocess.run(
                        pm_command,
                        cwd=str(presentmon_path.parent),
                        stdout=subprocess.DEVNULL,
                        stderr=error_file,
                        timeout=int(cfg.settings.benchmark_duration) + 60,
                        check=False,
                    )

                print(
                    f"  Run {repeat}/{cfg.settings.benchmark_repeats}: "
                    f"{cfg.settings.benchmark_duration}s PresentMon"
                    + (" + ETW" if etw_enabled else "")
                )
                if etw_enabled:
                    assert xperf_path is not None
                    active_etl_path = etl_path
                    active_run_dir = run_dir
                    _start_etw(xperf_path, run_dir)
                    active_trace = True

                pm_command = [
                    str(presentmon_path),
                    "-no_top",
                    "-timed",
                    str(cfg.settings.benchmark_duration),
                    "-process_name",
                    subject.name,
                    "-output_file",
                    str(csv_path),
                    "-terminate_after_timed",
                    "-session_name",
                    f"AGAB_{session_stamp.replace('-', '')}_{index:02d}_{repeat:02d}",
                ]
                with pm_stderr.open("w", encoding="utf-8", errors="replace") as error_file:
                    pm_result = subprocess.run(
                        pm_command,
                        cwd=str(presentmon_path.parent),
                        stdout=subprocess.DEVNULL,
                        stderr=error_file,
                        timeout=int(cfg.settings.benchmark_duration) + 60,
                        check=False,
                    )

                logger_stats: dict[str, int | None] = {}
                trace_lost_events: int | None = None
                trace_lost_buffers: int | None = None
                trace_realtime_lost_buffers: int | None = None
                trace_loss_known: bool | None = None
                trace_loss_detected: bool | None = None
                trace_stats_path: Path | None = None
                etw: dict[str, Any] = {"dpc": {}, "isr": {}}
                parse_status = "not_collected"

                if etw_enabled:
                    assert xperf_path is not None
                    try:
                        logger_stats = query_kernel_logger_stats(
                            xperf_path,
                            run_dir / "xperf-live-kernel-logger.txt",
                        )
                    except Exception as exc:
                        LOG.warning("Unable to query live ETW loss counters: %s", exc)

                    _stop_etw(xperf_path, etl_path, run_dir)
                    active_trace = False
                    active_etl_path = None
                    active_run_dir = None

                if pm_result.returncode != 0:
                    raise RuntimeError(
                        f"PresentMon failed for {candidate.candidate_id} run {repeat} "
                        f"(exit {pm_result.returncode}); see {pm_stderr}."
                    )
                if not csv_path.is_file() or csv_path.stat().st_size == 0:
                    raise RuntimeError(f"PresentMon did not create valid data: {csv_path}")

                if etw_enabled:
                    assert xperf_path is not None
                    if not etl_path.is_file() or etl_path.stat().st_size == 0:
                        raise RuntimeError(f"xperf did not create an ETL trace: {etl_path}")

                    trace_stats_path = run_dir / "tracestats.txt"
                    _run_command(
                        [
                            str(xperf_path), "-i", str(etl_path), "-o",
                            str(trace_stats_path), "-a", "tracestats", "-timespan", "actual",
                        ],
                        timeout=120,
                        stdout_path=run_dir / "xperf-tracestats-generation.txt",
                    )
                    trace_stats_text = trace_stats_path.read_text(encoding="utf-8", errors="replace")
                    trace_lost_events = _parse_lost_counter(
                        trace_stats_text, (r"events?\s+lost", r"lost\s+events?")
                    )
                    trace_lost_buffers = _parse_lost_counter(
                        trace_stats_text, (r"buffers?\s+lost", r"lost\s+buffers?")
                    )
                    trace_lost_events = (
                        logger_stats.get("events_lost")
                        if logger_stats.get("events_lost") is not None
                        else trace_lost_events
                    )
                    trace_lost_buffers = (
                        logger_stats.get("log_buffers_lost")
                        if logger_stats.get("log_buffers_lost") is not None
                        else trace_lost_buffers
                    )
                    trace_realtime_lost_buffers = logger_stats.get("real_time_buffers_lost")
                    trace_loss_known = (
                        trace_lost_events is not None
                        and trace_lost_buffers is not None
                        and trace_realtime_lost_buffers is not None
                    )
                    trace_loss_detected = any(
                        int(value) > 0
                        for value in (
                            trace_lost_events,
                            trace_lost_buffers,
                            trace_realtime_lost_buffers,
                        )
                        if value is not None
                    )

                    _run_command(
                        [str(xperf_path), "-i", str(etl_path), "-o", str(report_path), "-a", "dpcisr"],
                        timeout=120,
                        stdout_path=run_dir / "xperf-report-generation.txt",
                    )
                    report_text = report_path.read_text(encoding="utf-8", errors="replace")
                    try:
                        etw = parse_dpcisr_report(report_text)
                        parse_status = "parsed"
                    except ValueError as exc:
                        etw = {"dpc": {}, "isr": {}}
                        parse_status = f"raw_report_only: {exc}"

                frame = analyze_presentmon_csv(csv_path)
                dpc = etw.get("dpc", {})
                isr = etw.get("isr", {})
                record = {
                    "candidate_id": candidate.candidate_id,
                    "kind": candidate.kind,
                    "processors": list(candidate.processors),
                    "group": candidate.group,
                    "core_index": candidate.core_index,
                    "repeat": repeat,
                    "etw_enabled": etw_enabled,
                    **frame,
                    "dpc_event_count": dpc.get("event_count"),
                    "dpc_total_execution_us": dpc.get("total_execution_us"),
                    "dpc_mean_execution_us": dpc.get("mean_execution_us"),
                    "dpc_p95_bucket_upper_us": dpc.get("p95_bucket_upper_us"),
                    "dpc_p99_bucket_upper_us": dpc.get("p99_bucket_upper_us"),
                    "dpc_max_bucket_upper_us": dpc.get("max_nonempty_bucket_upper_us"),
                    "dpc_gpu_module_execution_us": dpc.get("gpu_module_execution_us"),
                    "dpc_per_cpu_execution_us": dpc.get("per_cpu_execution_us", {}),
                    "dpc_gpu_per_cpu_execution_us": dpc.get("gpu_per_cpu_execution_us", {}),
                    "isr_event_count": isr.get("event_count"),
                    "isr_total_execution_us": isr.get("total_execution_us"),
                    "isr_mean_execution_us": isr.get("mean_execution_us"),
                    "isr_p95_bucket_upper_us": isr.get("p95_bucket_upper_us"),
                    "isr_p99_bucket_upper_us": isr.get("p99_bucket_upper_us"),
                    "isr_max_bucket_upper_us": isr.get("max_nonempty_bucket_upper_us"),
                    "isr_gpu_module_execution_us": isr.get("gpu_module_execution_us"),
                    "isr_per_cpu_execution_us": isr.get("per_cpu_execution_us", {}),
                    "isr_gpu_per_cpu_execution_us": isr.get("gpu_per_cpu_execution_us", {}),
                    "trace_lost_events": trace_lost_events,
                    "trace_lost_buffers": trace_lost_buffers,
                    "trace_realtime_lost_buffers": trace_realtime_lost_buffers,
                    "trace_loss_known": trace_loss_known,
                    "trace_loss_detected": trace_loss_detected,
                    "xperf_kernel_logger_stats": logger_stats if etw_enabled else None,
                    "trace_stats": (
                        str(trace_stats_path.relative_to(session_dir))
                        if trace_stats_path is not None else None
                    ),
                    "etw_parse_status": parse_status,
                    "presentmon_csv": str(csv_path.relative_to(session_dir)),
                    "dpcisr_report": (
                        str(report_path.relative_to(session_dir)) if etw_enabled else None
                    ),
                    "etl": (
                        str(etl_path.relative_to(session_dir))
                        if etw_enabled and cfg.xperf.save_etls else None
                    ),
                }
                run_records.append(record)
                _atomic_json(
                    run_dir / "metrics.json",
                    {
                        "collection_mode": "presentmon+etw" if etw_enabled else "presentmon-only",
                        "presentmon": frame,
                        "etw": etw if etw_enabled else None,
                        "record": record,
                    },
                )
                if etw_enabled and not cfg.xperf.save_etls:
                    etl_path.unlink(missing_ok=True)

                if etw_enabled:
                    print(
                        f"    Avg {frame['average_present_fps']:.2f} FPS | "
                        f"P99 {frame['p99_present_frametime_ms']:.3f} ms | "
                        f"DPC {dpc.get('event_count', 'n/a')} events | "
                        f"DPC P99 <= {dpc.get('p99_bucket_upper_us', 'n/a')} us | "
                        f"GPU DPC {dpc.get('gpu_module_execution_us', 'n/a')} us | "
                        f"ETW loss {trace_lost_events if trace_lost_events is not None else 'unknown'} | "
                        f"{parse_status}"
                    )
                else:
                    print(
                        f"    Avg {frame['average_present_fps']:.2f} FPS | "
                        f"P95 {frame['p95_present_frametime_ms']:.3f} ms | "
                        f"P99 {frame['p99_present_frametime_ms']:.3f} ms | "
                        f"1% Low {frame['one_percent_low_fps']:.2f} FPS | "
                        f"0.1% Low {frame['zero_point_one_percent_low_fps']:.2f} FPS"
                    )

            _terminate_process(benchmark_process)
            benchmark_process = None

        summary = _write_summary(session_dir, run_records)
        manifest["status"] = "completed"
        manifest["completed_local"] = dt.datetime.now().astimezone().isoformat()
        manifest["completed_runs"] = len(run_records)
        manifest["summary_candidates"] = len(summary)
        _atomic_json(session_dir / "manifest.json", manifest)

    except KeyboardInterrupt as exc:
        primary_error = exc
        manifest["status"] = "cancelled"
        manifest["failure"] = "KeyboardInterrupt"
        LOG.warning("Benchmark interrupted by user; attempting cleanup and affinity restoration.")
    except Exception as exc:
        primary_error = exc
        manifest["status"] = "failed"
        manifest["failure"] = str(exc)
        LOG.exception("Benchmark failed; attempting cleanup and affinity restoration.")
    finally:
        if active_trace and xperf_path is not None:
            try:
                if active_etl_path is not None and active_run_dir is not None:
                    _stop_etw(xperf_path, active_etl_path, active_run_dir)
            except Exception as exc:
                LOG.exception("Unable to stop ETW trace cleanly: %s", exc)
                try:
                    subprocess.run(
                        [str(xperf_path), "-stop"],
                        capture_output=True,
                        text=True,
                        errors="replace",
                        timeout=30,
                        check=False,
                    )
                except Exception:
                    LOG.exception("Fallback ETW stop also failed.")
        _terminate_process(benchmark_process)

        if affinity_changes_started:
            try:
                restore_affinity(snapshot, restart_driver)
                write_affinity_journal(backup_path, snapshot, "restored")
                manifest["affinity_restore_status"] = "restored"
                print(f"\n[RESTORE] Original GPU affinity settings restored. Backup: {backup_path}")
            except Exception as exc:
                restore_error = exc
                write_affinity_journal(backup_path, snapshot, "pending", str(exc))
                manifest["affinity_restore_status"] = "FAILED - recovery required"
                LOG.exception("CRITICAL: GPU affinity restore failed. Backup retained at %s", backup_path)
        else:
            write_affinity_journal(backup_path, snapshot, "not_modified")
            manifest["affinity_restore_status"] = "not_modified"

        manifest["finished_local"] = dt.datetime.now().astimezone().isoformat()
        manifest["completed_runs"] = len(run_records)
        _atomic_json(session_dir / "manifest.json", manifest)
        if run_records:
            _write_summary(session_dir, run_records)

    if restore_error is not None:
        raise RuntimeError(
            f"GPU affinity could not be fully restored. Run recovery using {backup_path}. "
            f"Details: {restore_error}"
        )
    if primary_error is not None:
        if isinstance(primary_error, KeyboardInterrupt):
            print("\nBenchmark cancelled. GPU affinity restoration was attempted.")
            return 130
        raise primary_error

    print(f"\nBenchmark completed. Results: {session_dir}")
    print("Summary: summary.csv and summary.json")
    if etw_enabled:
        print("Each repetition has its own PresentMon CSV, DPC/ISR report, and optional ETL.")
        print("DPC/ISR metrics are execution-duration measurements; queue-wait latency is not measured.")
    else:
        print("Each repetition has its own PresentMon CSV and metrics.json. No Xperf/ETW files were collected.")
    return 0
