# AutoGpuAffinity — Benchmark Lab

AutoGpuAffinity compares GPU interrupt-affinity candidates by running a repeatable graphics workload and collecting PresentMon plus Windows ETW DPC/ISR data for every measurement.

> **Important:** the benchmark changes GPU interrupt-affinity registry values and restarts the display driver. The application saves the original values before the first change and attempts to restore them on normal exit, errors, or Ctrl+C. A recovery journal is retained in the session directory. A hard power loss or forced termination can prevent cleanup; the next launch detects a pending journal and offers to restore it. Driver restarts can temporarily interrupt the display.

## What Benchmark Lab tests

The default configuration runs candidates in this exact order:

1. Every active logical processor individually: LP0, LP1, ... LP11.
2. Each physical core's SMT sibling pair, discovered from Windows CPU Set topology: LP0+LP1, LP2+LP3, ... .

On a six-core / twelve-thread Ryzen 5 5600 this is 18 candidates: 12 single-LP masks followed by 6 two-LP masks. The program does not assume that processor numbering is the same on every computer; it discovers siblings from Windows CPU Set records. The current implementation supports a single processor group and KAFFINITY masks up to 64 LPs.

For every candidate:

- Apply one GPU interrupt-affinity mask and restart the detected GPU device(s).
- Start the same bundled graphics workload without restricting the benchmark process to the selected LPs.
- Warm up for 5 seconds (configurable).
- Capture three separate 90-second measurements (configurable).
- During every measurement, capture PresentMon and an xperf kernel ETW trace for DPC/ISR.
- The kernel ETW logger uses a fixed pool of 64 × 256-KB buffers (16 MB) for comparable capture capacity across candidates.
- Query the live NT Kernel Logger counters after each sample and save Events Lost, Log Buffers Lost, and Real Time Buffers Lost where reported.
- Stop only the process and tracing session started by this run.
- Move to the next candidate.

The three repetitions use one benchmark-process launch per candidate; PresentMon and ETW are restarted independently for each 90-second sample. Candidate order is singles first, then SMT pairs, as listed above. No Windows-default baseline is added to this sweep.

## Requirements

- Windows 10 or later, 64-bit.
- Run the program elevated (Administrator).
- Install **Windows Performance Toolkit** from the Windows ADK. Benchmark Lab requires `xperf.exe`; it does not silently omit DPC/ISR measurements.
- Ensure the configured `xperf.exe` path in `config.ini` is correct.
- Close other tools that own the NT Kernel Logger / a kernel ETW trace before testing. Benchmark Lab checks for an active kernel logger and refuses to stop another tool's session.
- Do not run another GPU-affinity utility during the experiment.
- Keep the same graphics settings and avoid unrelated background workloads.

## Configuration

The packaged `config.ini` uses these defaults:

```ini
[settings]
cache_duration=5
benchmark_duration=90
benchmark_repeats=3
include_smt_pairs=true
custom_cpus=[]
api=1
sync_driver_affinity=false

[xperf]
enabled=true
save_etls=true
```

- `cache_duration`: warm-up after starting each candidate's benchmark process.
- `benchmark_duration`: duration of each independent measurement.
- `benchmark_repeats`: number of measurements per candidate.
- `include_smt_pairs`: append one mask for each pair of SMT siblings.
- `custom_cpus`: optional subset of logical processors. Empty means every active LP. Pair tests are included only when both siblings are selected.
- `sync_driver_affinity=false`: the benchmark process remains unrestricted; only GPU interrupt affinity changes.
- `xperf.enabled=true`: mandatory for Benchmark Lab DPC/ISR measurements.
- `xperf.save_etls=true`: retain each raw ETL trace for later inspection in WPA. Set it to false to keep the PresentMon CSV and text DPC/ISR report but remove the larger ETL files after analysis.

For the default Ryzen 5 5600 plan, the run produces 54 PresentMon CSV files and 54 DPC/ISR reports. With ETL retention enabled it also stores 54 raw kernel traces; required disk space depends on the system's interrupt activity.

## Results

A session is created under `captures/AutoGpuAffinity-<timestamp>/`:

- `manifest.json`: topology, test configuration, candidate plan, status and restoration result.
- `affinity-backup.json`: original registry values and recovery status.
- `summary.csv` / `summary.json`: median, minimum and maximum across the available repeats for every candidate.
- `<candidate>/run-01/`, `run-02/`, `run-03/`: separate `presentmon.csv`, `dpcisr.txt`, `metrics.json`, command logs and (optionally) `kernel.etl`.

PresentMon statistics include average present FPS, P95/P99/P99.9 present frametime, 1% Low, 0.1% Low, display-change FPS when available, and dropped Present events.

The xperf report is parsed for:

- DPC and ISR event counts.
- Total and mean execution time.
- Execution-time histogram bucket upper bounds for P95/P99.
- Per-logical-processor execution time.
- Per-logical-processor execution time for NVIDIA / Windows graphics modules where reported.
- ETW lost-event and lost-buffer counters, so captures with incomplete trace data can be flagged.

**Interpretation note:** xperf `dpcisr` measures DPC/ISR execution durations and CPU time. Its histogram-derived P95/P99 values are bucket upper bounds, not exact event percentiles. This report does **not** measure time waiting in the DPC queue; queue-wait latency is a separate ETW analysis problem. Raw ETLs are retained by default so the traces can be reopened in Windows Performance Analyzer.

The program does not select a single winner using one FPS number. Compare the three repetitions, their spread, frametime tails, DPC/ISR measurements, and per-LP distribution. A result smaller than the run-to-run variation should be treated as a tie.

## Safety and recovery

Before changing affinity, Benchmark Lab snapshots the original `DevicePolicy` and `AssignmentSetOverride` values for each detected GPU PnP device under the 64-bit registry view. It records the snapshot before making changes and restores the original values exactly, including whether either value or the affinity-policy key was originally absent.

If a previous run was forcibly interrupted and its journal remains pending, the next Benchmark Lab launch asks whether to restore the saved settings before proceeding. Do not delete a pending `affinity-backup.json` until the original settings have been restored.

The tool does not globally terminate processes named `xperf.exe`, PresentMon, or the benchmark. It manages the processes it starts and will not issue a blanket `xperf -stop` to an existing trace at startup.

## Real-game diagnostic capture

The `--capture-game` mode records a running game's actual frame presentation alongside per-logical-CPU utilisation and Windows CPU Set state. It is diagnostic-only: it does not change affinity or restart the display driver.

Example from an elevated terminal:

```bat
AutoGpuAffinity.exe --capture-game deadlock.exe --duration 180 --sample-interval 0.5
```

The CPU Set `Parked` bit is the Windows scheduler/power-management parking state. It is not a direct measurement of C-states, clock residency, or effective frequency.

## Other commands

```text
AutoGpuAffinity.exe --help
AutoGpuAffinity.exe --version
AutoGpuAffinity.exe --analyze "<directory containing legacy CPU-<id>.csv files>"
AutoGpuAffinity.exe --apply-affinity <logical-processor>
```

`--apply-affinity` is a manual one-off operation. Benchmark Lab is the recommended path for controlled multi-candidate measurements.