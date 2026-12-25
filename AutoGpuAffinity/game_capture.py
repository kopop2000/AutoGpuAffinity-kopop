"""Capture real-game frametimes, per-logical-CPU utilisation, and Windows CPU Set state.

Diagnostic-only: this module never changes interrupt affinity or restarts drivers.
"""
from __future__ import annotations

import ctypes
import datetime as dt
import json
import os
import platform
import struct
import subprocess
import time
from pathlib import Path
from typing import Any

import psutil

CPU_SET_INFORMATION_CPU_SET = 0
CPU_SET_STRUCT = struct.Struct("<IIIH7B3xQ")
ERROR_INSUFFICIENT_BUFFER = 122


def parse_cpu_set_buffer(data: bytes) -> list[dict[str, Any]]:
    """Parse variable-sized SYSTEM_CPU_SET_INFORMATION records."""
    result: list[dict[str, Any]] = []
    offset = 0
    view = memoryview(data)
    while offset < len(view):
        if len(view) - offset < 8:
            if any(view[offset:]):
                raise ValueError("truncated CPU Set information header")
            break
        size, info_type = struct.unpack_from("<II", view, offset)
        if size < 8 or offset + size > len(view):
            raise ValueError(f"invalid CPU Set record size {size} at offset {offset}")
        if info_type == CPU_SET_INFORMATION_CPU_SET:
            if size < CPU_SET_STRUCT.size:
                raise ValueError(f"CPU Set record is too small: {size} bytes")
            (
                _record_size, _record_type, cpu_set_id, group,
                logical_processor_index, core_index, last_level_cache_index,
                numa_node_index, efficiency_class, flags, scheduling_class,
                allocation_tag,
            ) = CPU_SET_STRUCT.unpack_from(view, offset)
            result.append({
                "cpu_set_id": cpu_set_id,
                "group": group,
                "logical_processor_index": logical_processor_index,
                "core_index": core_index,
                "last_level_cache_index": last_level_cache_index,
                "numa_node_index": numa_node_index,
                "efficiency_class": efficiency_class,
                "parked": bool(flags & 0x01),
                "allocated": bool(flags & 0x02),
                "allocated_to_target_process": bool(flags & 0x04),
                "real_time": bool(flags & 0x08),
                "scheduling_class": scheduling_class,
                "allocation_tag": allocation_tag,
            })
        offset += size
    return result


def query_system_cpu_sets() -> list[dict[str, Any]]:
    """Read current CPU Set state through GetSystemCpuSetInformation (Windows 10+)."""
    if os.name != "nt":
        raise OSError("CPU Set state capture is supported only on Windows 10 or later")
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    get_cpu_sets = kernel32.GetSystemCpuSetInformation
    get_cpu_sets.argtypes = [
        ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong),
        ctypes.c_void_p, ctypes.c_ulong,
    ]
    get_cpu_sets.restype = ctypes.c_int
    required = ctypes.c_ulong(0)
    ok = get_cpu_sets(None, 0, ctypes.byref(required), None, 0)
    if not ok and ctypes.get_last_error() != ERROR_INSUFFICIENT_BUFFER:
        raise ctypes.WinError(ctypes.get_last_error())
    if required.value == 0:
        return []
    buffer = ctypes.create_string_buffer(required.value)
    returned = ctypes.c_ulong(0)
    if not get_cpu_sets(
        ctypes.cast(buffer, ctypes.c_void_p), required.value,
        ctypes.byref(returned), None, 0,
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    return parse_cpu_set_buffer(buffer.raw[:returned.value])


def _find_running_processes(process_name: str) -> list[dict[str, Any]]:
    wanted = Path(process_name).name.casefold()
    matches: list[dict[str, Any]] = []
    for proc in psutil.process_iter(["pid", "name"]):
        try:
            name = proc.info.get("name") or ""
            if name.casefold() == wanted:
                matches.append({"pid": proc.info["pid"], "name": name})
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue
    return matches


def _presentmon_path(program_dir: Path) -> Path:
    candidates = (
        program_dir / "bin" / "PresentMon" / "PresentMon-1.10.0-x64.exe",
        program_dir / "bin" / "PresentMon" / "PresentMon-1.6.0-x64.exe",
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise FileNotFoundError("bundled PresentMon executable was not found in bin/PresentMon")


def capture_game(
    process_name: str,
    duration: int = 120,
    interval: float = 0.5,
    output_dir: str = "captures/game-captures",
) -> int:
    """Capture PresentMon plus periodic CPU utilisation and CPU Set parking snapshots."""
    if os.name != "nt":
        print("[GAME CAPTURE] This mode can run only on Windows 10 or later.")
        return 2
    if not process_name or not Path(process_name).name.lower().endswith(".exe"):
        print("[GAME CAPTURE] Specify an executable name, for example Deadlock.exe.")
        return 2
    if duration < 10 or duration > 86400:
        print("[GAME CAPTURE] Duration must be between 10 and 86400 seconds.")
        return 2
    if interval < 0.1 or interval > 10:
        print("[GAME CAPTURE] Sampling interval must be between 0.1 and 10 seconds.")
        return 2

    program_dir = Path.cwd()
    try:
        presentmon = _presentmon_path(program_dir)
        processes = _find_running_processes(process_name)
        if not processes:
            print(f"[GAME CAPTURE] {process_name} is not running. Start the game and enter a repeatable scene first.")
            return 2
        initial_cpu_sets = query_system_cpu_sets()
        if not initial_cpu_sets:
            print("[GAME CAPTURE] Windows returned no CPU Set records; cannot record core parking.")
            return 2
    except (OSError, ValueError) as exc:
        print(f"[GAME CAPTURE] {exc}")
        return 2

    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    session_dir = Path(output_dir) / f"GameCapture-{stamp}"
    session_dir.mkdir(parents=True, exist_ok=False)
    frametime_csv = session_dir / "presentmon.csv"
    cpu_log = session_dir / "cpu-telemetry.jsonl"
    stderr_log = session_dir / "presentmon-stderr.txt"
    metadata_path = session_dir / "metadata.json"
    metadata = {
        "started_local": dt.datetime.now().astimezone().isoformat(),
        "process_name": process_name,
        "matched_processes": processes,
        "duration_seconds_requested": duration,
        "sampling_interval_seconds": interval,
        "windows_version": platform.platform(),
        "logical_cpu_count_psutil": psutil.cpu_count(logical=True),
        "physical_cpu_count_psutil": psutil.cpu_count(logical=False),
        "cpu_sets_initial": initial_cpu_sets,
        "notes": [
            "Diagnostic capture only: no interrupt affinity or driver state is changed.",
            "Parked is the Windows CPU Set Parked flag, not a direct measurement of C-states or core clock residency.",
            "CPU utilisation is sampled per logical processor using psutil.",
        ],
    }
    metadata_path.write_text(json.dumps(metadata, indent=2), encoding="utf-8")
    command = [
        str(presentmon), "-no_top", "-timed", str(duration),
        "-process_name", Path(process_name).name,
        "-output_file", str(frametime_csv.resolve()),
        "-terminate_after_timed",
    ]
    print(f"[GAME CAPTURE] Recording {process_name} for {duration} seconds.")
    print(f"[GAME CAPTURE] Output: {session_dir.resolve()}")
    print("[GAME CAPTURE] Do not change graphics settings or workload during this capture.")

    start = time.monotonic()
    try:
        with stderr_log.open("w", encoding="utf-8", errors="replace") as error_file:
            monitor = subprocess.Popen(
                command, cwd=str(presentmon.parent),
                stdout=subprocess.DEVNULL, stderr=error_file,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            psutil.cpu_percent(percpu=True)  # prime the per-CPU counters
            with cpu_log.open("w", encoding="utf-8", newline="\n") as log_file:
                while monitor.poll() is None and (time.monotonic() - start) < duration + 30:
                    remaining = duration - (time.monotonic() - start)
                    time.sleep(min(interval, max(0.05, remaining)))
                    utilisation = psutil.cpu_percent(percpu=True)
                    cpu_sets = query_system_cpu_sets()
                    record = {
                        "elapsed_seconds": round(time.monotonic() - start, 3),
                        "sample_local": dt.datetime.now().astimezone().isoformat(),
                        "per_logical_cpu_utilisation_percent": utilisation,
                        "cpu_sets": cpu_sets,
                    }
                    log_file.write(json.dumps(record, separators=(",", ":")) + "\n")
                    log_file.flush()
            return_code = monitor.wait(timeout=10)
    except (OSError, subprocess.SubprocessError, psutil.Error) as exc:
        print(f"[GAME CAPTURE] Capture failed: {exc}")
        return 1
    finally:
        if "monitor" in locals() and monitor.poll() is None:
            monitor.terminate()
            try:
                monitor.wait(timeout=5)
            except subprocess.TimeoutExpired:
                monitor.kill()
                monitor.wait(timeout=5)

    metadata["finished_local"] = dt.datetime.now().astimezone().isoformat()
    metadata["duration_seconds_actual"] = round(time.monotonic() - start, 3)
    metadata["presentmon_return_code"] = return_code
    metadata["presentmon_csv_created"] = frametime_csv.is_file()
    metadata_path.write_text(json.dumps(metadata, indent=2), encoding="utf-8")
    if return_code != 0 or not frametime_csv.is_file():
        print(f"[GAME CAPTURE] PresentMon failed (exit code {return_code}). See {stderr_log}.")
        return 1
    print("[GAME CAPTURE] Capture completed.")
    print(f"[GAME CAPTURE] Frame data: {frametime_csv}")
    print(f"[GAME CAPTURE] CPU/parking telemetry: {cpu_log}")
    return 0
