# Original eight-knob inventory on bart

Read-only inspection of `bart`, kernel `5.15.0-89-lowlatency`.
Raw inventory, including all per-CPU C-state paths and values:
`bart:/work_dir/bart_knob_inventory.json`.

All eight logical knobs have corresponding readable interfaces. All inspected
control files pass an `os.access(path, os.W_OK)` check as the remote root user.
The initial inventory did not write any knob values. A later guarded experiment
attempt and a focused percentage-control probe are documented below; they show
that file availability does not imply the original paper's full ranges are usable.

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
  and their writes were verified by readback during the run below. Their individual
  causal effects on performance have not been isolated.
- Existence does not establish workload relevance: busy polling may provide no
  benefit to a CPU benchmark or an in-process database benchmark without a
  relevant network/socket busy-polling path.

Existing setters: `src/optimizer/parameter_manager.py`.
## Guarded range verification

A subsequent attempt using the original eight-knob ranges was stopped before
baseline measurement: writing `min_perf_pct=0` reported success but read back
`45`. The controller's default initialization already requests zero, so the
readback guard rejected initialization. All 71 captured raw controls were restored
and verified. Attempt artifacts: `bart:/work_dir/concurrent_experiment_l6tnz857/`.

A separate focused probe confirmed the same behavior for both percentage files:

| File | Requested | Read back |
|---|---:|---:|
| `intel_pstate/min_perf_pct` | 0 | 45 |
| `intel_pstate/max_perf_pct` | 0 | 45 |

Probe log: `bart:/work_dir/bart_perf_pct_probe.json`. Original percentage values
and per-policy frequency bounds were restored and verified after probing.
This establishes that the original 0–100 ranges cannot be treated as exact applied
values on bart. The subsequently approved run used 45–100 for both percentage
controls, enforced min <= max, and verified every parameter batch by readback.

## Completed hardware-adapted experiment

Config: `config/concurrent_cpu_silo_8knobs.json`. Six knobs retain the original
CPU/Silo experiment ranges; only the two percentage ranges change to 45–100.
The governor is fixed at `performance`, not exposed as a tuning dimension.

Initialization/reset now snapshots the live percentage limits once per Python
process in `get_perf_percentage_defaults()` instead of assuming 0/100. Dedicated
unit tests verify initialization, persistence across later trials, and reset.

The remote experimental protocol establishes the baseline from the observed
pre-run eight-knob state plus a fixed performance governor. It captures all
71 relevant raw controls, audits parameter readback, orders percentage updates to
respect min <= max, and restores/verifies the original controls after completion.
The baseline had min_perf_pct=45, max_perf_pct=100 and all idle states enabled
(represented as cstate_max=C6 on this host).

Results: `bart:/work_dir/concurrent_experiment_vlzl0oi1/`.
Timing: a five-second baseline, ten five-second tuning windows, and five
five-second frozen windows, in outside-of-window mode.

| Metric | Baseline | Mean of frozen windows | Change |
|---|---:|---:|---:|
| CPU throughput (events/s) | 771.406 | 795.282 | +3.10% |
| Silo maximum interval p99 (ms) | 0.272 | 0.2472 | -9.12% |

Mean frozen balanced score: 1.02835. The per-window minimum normalized score is
averaged here; this is not necessarily the minimum of the two aggregate ratios.
Final settings:

```json
{
  "min_granularity_ns": 5000000,
  "latency_ns": 40000000,
  "wakeup_granularity_ns": 6000000,
  "migration_cost_ns": 750000,
  "napi_busy_poll": 35,
  "min_perf_pct": 90,
  "max_perf_pct": 100,
  "cstate_max": "C3",
  "scaling_governor": "performance"
}
```

Verification: 52 targeted tests passed remotely, all 23 write/readback batches
succeeded, all 16 metric windows were present, no workload processes remained,
and all 71 original controls were restored and independently checked. The result
folder contains the effective config, original/baseline controls, readback audit,
application/system metrics, LLM logs, optimizer history, and summary. Its
`provenance/` directory retains the remote protocol runners, parameter-manager
source, config, hashes, and selected environment versions.

This is one short exploratory run against one baseline window, not a statistically
conclusive improvement or a replication of the paper's full evaluation.
