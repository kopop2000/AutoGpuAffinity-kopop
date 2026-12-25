# AutoGpuAffinity

[![Downloads](https://img.shields.io/github/downloads/valleyofdoom/AutoGpuAffinity/total.svg)](https://github.com/valleyofdoom/AutoGpuAffinity/releases)

<img src="/assets/img/example-output.png" width="1000">

> [!IMPORTANT]
> Restarting a GPU driver during the legacy affinity benchmark can temporarily interrupt the display. Use the original sweep only when you understand this risk.

## Usage

\`\`\`text
AutoGpuAffinity [-h] [--config CONFIG] [--analyze CSV_DIRECTORY]
                [--apply-affinity CPU] [--capture-game PROCESS.EXE]
                [--duration SECONDS] [--sample-interval SECONDS]
                [--output-dir DIRECTORY]
\`\`\`

### Real-game diagnostic capture (new test mode)

The new \`--capture-game\` mode records a running game's actual frame presentation alongside CPU telemetry. It does **not** change GPU interrupt affinity, restart the display driver, or terminate unrelated processes.

1. Launch the game and enter a repeatable scene.
2. Keep the same graphics settings, cap, resolution, and scene for the entire capture.
3. Run this from the directory containing \`AutoGpuAffinity.exe\`:

   \`\`\`bat
   AutoGpuAffinity.exe --capture-game deadlock.exe --duration 180 --sample-interval 0.5
   \`\`\`

4. The session folder contains:
   - \`presentmon.csv\` — frame presentation data from the bundled PresentMon executable.
   - \`cpu-telemetry.jsonl\` — per-logical-processor utilisation and CPU Set state samples.
   - \`metadata.json\` — capture parameters, detected CPU topology, and initial CPU Set state.
   - \`presentmon-stderr.txt\` — PresentMon diagnostic output.

The CPU Set \`Parked\` bit is the Windows scheduler/power-management parking state. It is **not** a measurement of CPU C-states, clock residency, or effective frequency. The application samples it periodically alongside per-logical-CPU utilisation so it can be correlated with frametime spikes. Windows documents the field in [SYSTEM_CPU_SET_INFORMATION](https://learn.microsoft.com/en-us/windows/win32/api/winnt/ns-winnt-system_cpu_set_information).

For a first comparison, collect at least three captures of the same repeatable workload. Avoid changing settings or running background benchmarks between captures. Compare the PresentMon data and telemetry together; do not select a winning CPU from a single short run.

**This first test mode is a recorder, not yet an automated GPU-affinity sweep.** It is intended to establish reliable real-game measurements before comparing affinity candidates. The original automated benchmark still uses its bundled Vulkan/D3D9 workload and is not equivalent to benchmarking an actual game.

### Legacy synthetic benchmark

The original automatic benchmark mode is retained for compatibility. Windows Performance Toolkit from the Windows ADK is required for optional DPC/ISR logging with xperf:
- [Windows ADK](https://learn.microsoft.com/en-us/windows-hardware/get-started/adk-install)

Maintain overclock settings with MSI Afterburner throughout the benchmark if applicable. Configure its path and profile in \`config.ini\`.

## Analyze Old Sessions

CSV logs can be analyzed at any time by passing the folder of CSVs to \`--analyze\`:

\`\`\`bat
AutoGpuAffinity.exe --analyze ".\\captures\\AutoGpuAffinity-170523162424\\CSVs\\"
\`\`\`

## Standalone Benchmarking

AutoGpuAffinity can be used as a regular benchmark if \`custom_cpus\` is set to a single core in \`config.ini\`. This synthetic workload is useful for diagnostics, but does not replace real-game capture.
