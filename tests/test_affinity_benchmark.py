import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "AutoGpuAffinity"))
from affinity_benchmark import (
    affinity_mask,
    analyze_presentmon_csv,
    build_candidates,
    parse_dpcisr_report,
    parse_kernel_logger_stats,
    _write_summary,
)
from config import Config


def topology():
    records = []
    for core in range(6):
        for sibling in range(2):
            lp = core * 2 + sibling
            records.append({
                "group": 0,
                "logical_processor_index": lp,
                "core_index": core * 2,
                "cpu_set_id": 256 + lp,
            })
    return records


class CandidatePlanTests(unittest.TestCase):
    def test_builds_all_12_singles_then_six_smt_pairs(self):
        plan = build_candidates(topology(), include_smt_pairs=True)
        self.assertEqual(len(plan), 18)
        self.assertEqual([item.candidate_id for item in plan[:12]], [
            f"LP{i:02d}" for i in range(12)
        ])
        self.assertEqual([item.candidate_id for item in plan[12:]], [
            "LP00+LP01",
            "LP02+LP03",
            "LP04+LP05",
            "LP06+LP07",
            "LP08+LP09",
            "LP10+LP11",
        ])

    def test_single_only_mode_has_twelve_candidates(self):
        plan = build_candidates(topology(), include_smt_pairs=False)
        self.assertEqual(len(plan), 12)
        self.assertTrue(all(item.kind == "single" for item in plan))

    def test_custom_selection_only_builds_complete_pairs(self):
        plan = build_candidates(topology(), selected_cpus=[0, 1, 2], include_smt_pairs=True)
        self.assertEqual(
            [item.candidate_id for item in plan],
            ["LP00", "LP01", "LP02", "LP00+LP01"],
        )

    def test_rejects_multiple_processor_groups(self):
        records = topology()
        records.append({
            "group": 1,
            "logical_processor_index": 0,
            "core_index": 0,
        })
        with self.assertRaises(ValueError):
            build_candidates(records)

    def test_rejects_unknown_logical_processor(self):
        with self.assertRaises(ValueError):
            build_candidates(topology(), selected_cpus=[12])


class AffinityMaskTests(unittest.TestCase):
    def test_single_masks(self):
        self.assertEqual(affinity_mask([0]), (1, b"\x01"))
        self.assertEqual(affinity_mask([1]), (2, b"\x02"))
        self.assertEqual(affinity_mask([11]), (2048, b"\x00\x08"))

    def test_smt_pair_masks(self):
        self.assertEqual(affinity_mask([0, 1]), (3, b"\x03"))
        self.assertEqual(affinity_mask([10, 11]), (3072, b"\x00\x0c"))

    def test_duplicates_are_removed(self):
        self.assertEqual(affinity_mask([0, 0, 1]), (3, b"\x03"))

    def test_rejects_empty_or_out_of_range(self):
        with self.assertRaises(ValueError):
            affinity_mask([])
        with self.assertRaises(ValueError):
            affinity_mask([64])


class KernelLoggerStatsTests(unittest.TestCase):
    def test_reads_nt_kernel_logger_lost_buffer_counters(self):
        output = """
Logger Name           : NT Kernel Logger
Logger Id             : ffff
Buffer Size           : 256
Minimum Buffers       : 64
Maximum Buffers       : 64
Number of Buffers     : 64
Free Buffers          : 31
Buffers Written       : 120
Events Lost           : 0
Log Buffers Lost      : 0
Real Time Buffers Lost: 0

Logger Name           : SomeUserSession
Logger Id             : 4
Events Lost           : 999
"""
        stats = parse_kernel_logger_stats(output)
        self.assertEqual(stats["buffer_size_kb"], 256)
        self.assertEqual(stats["minimum_buffers"], 64)
        self.assertEqual(stats["maximum_buffers"], 64)
        self.assertEqual(stats["events_lost"], 0)
        self.assertEqual(stats["log_buffers_lost"], 0)
        self.assertEqual(stats["real_time_buffers_lost"], 0)

    def test_handles_missing_kernel_logger(self):
        self.assertEqual(parse_kernel_logger_stats("Logger Name : AppSession"), {})


class EtwParserTests(unittest.TestCase):
    def test_parses_dpc_isr_counts_gpu_module_time_and_histogram(self):
        report = """
--------------------------
DPC Info
--------------------------
CPU Usage Summing By Module For the Whole Trace
CPU Usage from 0 us to 90000000 us:
     CPU 0 Usage,      CPU 1 Usage,
     usec      %,      usec      %, Module
      100   0.01,       200   0.02, "\\SystemRoot\\System32\\drivers\\nvlddmkm.sys"
       50   0.01,        25   0.00, "Unknown"

Total = 100
Elapsed Time, >        0 usecs AND <=       10 usecs,     95, or 95.00%
Elapsed Time, >       10 usecs AND <=       20 usecs,      5, or 5.00%
Total = 50 for module ntoskrnl.exe

--------------------------
Interrupt Info
--------------------------
CPU Usage Summing By Module For the Whole Trace
CPU Usage from 0 us to 90000000 us:
     CPU 0 Usage,      CPU 1 Usage,
     usec      %,      usec      %, Module
       40   0.01,        20   0.00, dxgkrnl.sys

Total = 10
Elapsed Time, >        0 usecs AND <=        5 usecs,      9, or 90.00%
Elapsed Time, >        5 usecs AND <=       10 usecs,      1, or 10.00%
"""
        parsed = parse_dpcisr_report(report)
        dpc = parsed["dpc"]
        isr = parsed["isr"]

        self.assertEqual(dpc["event_count"], 100)
        self.assertEqual(dpc["total_execution_us"], 375)
        self.assertEqual(dpc["mean_execution_us"], 3.75)
        self.assertEqual(dpc["gpu_module_execution_us"], 300)
        self.assertEqual(dpc["gpu_per_cpu_execution_us"], {"0": 100, "1": 200})
        self.assertEqual(dpc["per_cpu_execution_us"], {"0": 150, "1": 225})
        self.assertEqual(dpc["p95_bucket_upper_us"], 10)
        self.assertEqual(dpc["p99_bucket_upper_us"], 20)

        self.assertEqual(isr["event_count"], 10)
        self.assertEqual(isr["total_execution_us"], 60)
        self.assertEqual(isr["gpu_module_execution_us"], 60)
        self.assertEqual(isr["p95_bucket_upper_us"], 10)

    def test_parses_older_whitespace_table_format(self):
        report = """
DPC Info
CPU Usage Summing By Module For the Whole Trace
CPU Usage from 0 us to 1000000 us:
CPU 0 Usage CPU 1 Usage
usec % usec % Module
32 0.00 20 0.00 CLASSPNP.SYS
100 0.01 200 0.02 dxgkrnl.sys
Total = 10
Elapsed Time, > 0 usecs AND <= 1 usecs, 2, or 20.00%
Elapsed Time, > 1 usecs AND <= 2 usecs, 8, or 80.00%
Interrupt Info
CPU Usage Summing By Module For the Whole Trace
CPU Usage from 0 us to 1000000 us:
CPU 0 Usage CPU 1 Usage
usec % usec % Module
10 0.00 5 0.00 dxgkrnl.sys
Total = 2
Elapsed Time, > 0 usecs AND <= 1 usecs, 1, or 50.00%
Elapsed Time, > 1 usecs AND <= 2 usecs, 1, or 50.00%
"""
        parsed = parse_dpcisr_report(report)
        self.assertEqual(parsed["dpc"]["module_execution_us"]["CLASSPNP.SYS"], {"0": 32, "1": 20})
        self.assertEqual(parsed["dpc"]["gpu_module_execution_us"], 300)
        self.assertEqual(parsed["isr"]["gpu_module_execution_us"], 15)

    def test_rejects_unrecognized_report(self):
        with self.assertRaises(ValueError):
            parse_dpcisr_report("xperf produced an empty report")


class PresentMonTests(unittest.TestCase):
    def test_calculates_present_and_display_stats(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "presentmon.csv"
            path.write_text(
                "Application,msBetweenPresents,msBetweenDisplayChange,Dropped\n"
                "test.exe,2.0,2.5,0\n"
                "test.exe,4.0,5.0,1\n"
                "test.exe,2.0,2.5,0\n",
                encoding="utf-8",
            )
            result = analyze_presentmon_csv(path)
        self.assertEqual(result["frame_events"], 3)
        self.assertAlmostEqual(result["average_present_fps"], 375.0)
        self.assertEqual(result["p95_present_frametime_ms"], 4.0)
        self.assertEqual(result["dropped_present_events"], 1)
        self.assertAlmostEqual(result["average_display_change_fps"], 300.0)

    def test_rejects_csv_without_valid_present_times(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "presentmon.csv"
            path.write_text(
                "Application,msBetweenPresents\n"
                "test.exe,0\n",
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                analyze_presentmon_csv(path)


class PresentMonOnlySummaryTests(unittest.TestCase):
    def test_summary_marks_etw_as_unavailable_not_zero(self):
        with tempfile.TemporaryDirectory() as directory:
            session_dir = Path(directory)
            records = [{
                "candidate_id": "LP00",
                "kind": "single",
                "processors": [0],
                "repeat": 1,
                "etw_enabled": False,
                "average_present_fps": 240.0,
                "p95_present_frametime_ms": 4.2,
                "p99_present_frametime_ms": 5.1,
                "p999_present_frametime_ms": 7.0,
                "one_percent_low_fps": 190.0,
                "zero_point_one_percent_low_fps": 150.0,
                "average_display_change_fps": 239.0,
            }]
            summary = _write_summary(session_dir, records)
            saved = __import__("json").loads(
                (session_dir / "summary.json").read_text(encoding="utf-8")
            )

        row = summary[0]
        self.assertFalse(row["etw_enabled"])
        self.assertIsNone(row["all_etw_reports_parsed"])
        self.assertIsNone(row["all_trace_loss_counters_known"])
        self.assertIsNone(row["any_etw_trace_loss_detected"])
        self.assertIsNone(row["median_dpc_event_count"])
        self.assertFalse(saved["etw_enabled"])
        self.assertIn("not collected", saved["note"])


class PresentMonOnlyConfigTests(unittest.TestCase):
    def test_packaged_config_does_not_require_xperf(self):
        config_path = Path(__file__).resolve().parents[1] / "AutoGpuAffinity" / "config.ini"
        cfg = Config(str(config_path))
        self.assertFalse(cfg.xperf.enabled)
        self.assertEqual(cfg.settings.cache_duration, 5)
        self.assertEqual(cfg.settings.benchmark_duration, 90)
        self.assertEqual(cfg.settings.benchmark_repeats, 3)
        self.assertTrue(cfg.settings.include_smt_pairs)
        self.assertEqual(cfg.validate_config(), 0)


if __name__ == "__main__":
    unittest.main()
