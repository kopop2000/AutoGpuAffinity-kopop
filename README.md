# AutoGpuAffinity — Benchmark Lab (PresentMon-only default)

AutoGpuAffinity Benchmark Lab compares GPU interrupt-affinity candidates by running a repeatable graphics workload and collecting PresentMon frame-presentation data. **The packaged default no longer requires Xperf, Windows Performance Toolkit, or Windows ADK.** Optional ETW DPC/ISR collection remains available for users who already have Xperf installed.

> **Important:** the benchmark changes GPU interrupt-affinity registry values and restarts the display driver. The application saves the original values before the first change and attempts to restore them on normal exit, errors, or Ctrl+C. A recovery journal is retained in the session directory. A hard power loss or forced termination can prevent cleanup; the next launch detects a pending journal and offers to restore it. Driver restarts can temporarily interrupt the display.

## What Benchmark Lab tests

The default configuration runs candidates in this exact order:

1. Every active logical processor individually: LP0, LP1, ... LP11.
2. Each physical core's SMT sibling pair, discovered from Windows CPU Set topology: LP0+LP1, LP2+LP3, ... .

On a six-core / twelve-thread Ryzen 5 5600 this is 18 candidates: 12 single-LP masks followed by 6 two-LP masks. The program discovers SMT siblings from Windows CPU Set records instead of assuming that numbering is identical on every computer. The current implementation supports one processor group and KAFFINITY masks up to 64 LPs.

For every candidate:

- Apply one GPU interrupt-affinity mask and restart the detected GPU device(s).
- Start the same bundled graphics workload without restricting the benchmark process to the selected LPs.
- Warm up for 5 seconds (configurable).
- Capture three separate 90-second PresentMon measurements (configurable).
- Keep one benchmark-process launch per candidate; PresentMon starts a fresh capture for each repeat. There are no additional warm-ups between repeats.
- Restore the original GPU interrupt-affinity registry values after the complete sweep, including on errors or Ctrl+C.

The default Ryzen 5 5600 plan is 18 candidates and 54 independent PresentMon captures. No Windows-default baseline is added to this sweep.

## Requirements

- Windows 10 or later, 64-bit.
- Run the program elevated (Administrator).
- The bundled PresentMon executable is used automatically.
- **Xperf / Windows Performance Toolkit is not required in the default configuration.**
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
enabled=false
save_etls=false
```

- `cache_duration`: warm-up after starting each candidate's benchmark process.
- `benchmark_duration`: duration of each independent PresentMon capture.
- `benchmark_repeats`: number of measurements per candidate.
- `include_smt_pairs`: append one mask for each pair of SMT siblings.
- `custom_cpus`: optional subset of logical processors. Empty means every active LP. Pair tests are included only when both siblings are selected.
- `sync_driver_affinity=false`: the benchmark process remains unrestricted; only GPU interrupt affinity changes.
- `xperf.enabled=false`: recommended default. The program does not look for Xperf and does not start, query, or stop any ETW logger.
- `xperf.enabled=true`: optional advanced mode. Set `xperf.location` to a valid Xperf executable. This adds DPC/ISR execution-time reports, per-processor/module breakdowns, trace-loss counters, and optionally raw ETL files. It requires a working Windows Performance Toolkit installation.

## Results

A session is created under `captures/AutoGpuAffinity-<timestamp>/`:

- `manifest.json`: topology, test configuration, collection mode, candidate plan, status and restoration result.
- `affinity-backup.json`: original registry values and recovery status.
- `summary.csv` / `summary.json`: median, minimum and maximum across the available repeats for every candidate.
- `<candidate>/run-01/`, `run-02/`, `run-03/`: separate `presentmon.csv` and `metrics.json`, plus PresentMon diagnostics.
- When optional Xperf collection is enabled, each repeat also contains `dpcisr.txt`, trace statistics and, if requested, `kernel.etl`.

PresentMon statistics include average present FPS, P95/P99/P99.9 present frametime, 1% Low, 0.1% Low, display-change FPS when available, and dropped Present events. P95/P99/P99.9 are computed from captured `msBetweenPresents` values. Display-change FPS is reported separately and is not interchangeable with present FPS.

**PresentMon-only interpretation:** DPC/ISR, per-LP interrupt execution time, and ETW trace-loss metrics are not collected. Their fields remain blank/null in the summaries; they are not zero and must not be used to rank candidates. This mode compares the frame-presentation results only.

When ETW is enabled, Xperf `dpcisr` measures DPC/ISR execution durations, not time waiting in the DPC queue. Its histogram-derived P95/P99 values are bucket upper bounds, not exact event percentiles.

The program does not select a single winner using one FPS number. Compare all three repetitions, their spread, frametime tails, and whether an observed difference is larger than run-to-run variation.

## Safety and recovery

Before changing affinity, Benchmark Lab snapshots the original `DevicePolicy` and `AssignmentSetOverride` values for each detected GPU PnP device under the 64-bit registry view. It records the snapshot before making changes and restores the original values exactly, including whether either value or the affinity-policy key was originally absent.

If a previous run was forcibly interrupted and its journal remains pending, the next Benchmark Lab launch asks whether to restore the saved settings before proceeding. Do not delete a pending `affinity-backup.json` until the original settings have been restored.

PresentMon-only mode does not start, query, or stop ETW sessions and does not interact with Xperf. Optional ETW mode checks for an active NT Kernel Logger before starting and refuses to stop another tool's trace.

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
