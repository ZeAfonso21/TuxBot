# Original eight-knob inventory on bart

Read-only inspection of `bart`, kernel `5.15.0-89-lowlatency`.
Raw inventory, including all per-CPU C-state paths and values:
`bart:/work_dir/bart_knob_inventory.json`.

All eight logical knobs have corresponding readable interfaces. All inspected
control files pass an `os.access(path, os.W_OK)` check as the remote root user.
No knob values were written: accepted values, readback, runtime effects, and safe
ranges have not been tested by this inspection.

| TuxBot knob | Interface on bart | Observed value |
|---|---|---|
| `min_granularity_ns` | `/sys/kernel/debug/sched/min_granularity_ns` | `3000000` ns |
| `latency_ns` | `/sys/kernel/debug/sched/latency_ns` | `24000000` ns |
| `wakeup_granularity_ns` | `/sys/kernel/debug/sched/wakeup_granularity_ns` | `4000000` ns |
| `migration_cost_ns` | `/sys/kernel/debug/sched/migration_cost_ns` | `500000` ns |
| `napi_busy_poll` | `/proc/sys/net/core/busy_poll` (`net.core.busy_poll`) | `0` microseconds |
| `min_perf_pct` | `/sys/devices/system/cpu/intel_pstate/min_perf_pct` | `45` percent |
| `max_perf_pct` | `/sys/devices/system/cpu/intel_pstate/max_perf_pct` | `100` percent |
| `cstate_max` | `/sys/devices/system/cpu/cpu{0..7}/cpuidle/state{0..4}/disable` | All `0` (enabled) |

## Mapping details

- The four scheduler files are exposed through debugfs, already mounted at
  `/sys/kernel/debug`. Their older `/proc/sys/kernel/sched_*` counterparts are
  absent. The debugfs locations match TuxBot's existing `ParameterManager` paths.
- `napi_busy_poll` is TuxBot's alias for `net.core.busy_poll`; it is not a separate
  Linux file named `napi_busy_poll`.
- `cstate_max` is a logical setting implemented by writing individual idle-state
  `disable` flags, not a single file. There are 40 controls across eight CPUs.
  The observed state names are `POLL`, `C1`, `C1E`, `C3`, and `C6`. On CPU 0,
  state indices 0 through 4 correspond to those names in that order. The raw
  inventory records the name associated with every individual path. A flag of
  `0` enables a state; `1` disables it.
- The current CPU-frequency driver is `intel_cpufreq`, Intel P-state status is
  `passive`, and policy 0 uses `schedutil`. The percentage controls exist globally,
  but their actual effects under this driver mode still require verification.
- Existence does not establish workload relevance: busy polling may provide no
  benefit to a CPU benchmark or an in-process database benchmark without a
  relevant network/socket busy-polling path.

Existing setters: `src/optimizer/parameter_manager.py`.
This inventory does not change the experiment configuration or start a run.
