# Concurrent sysbench CPU and TailBench Silo tuning

`BenchmarkManager` implements `BenchmarkInterface`. The existing dual loop sees
one benchmark and one reward, while the manager owns multiple workload objects.
There is no separate supervisor process in this version.

## Run

Start with `config/concurrent_cpu_silo.json`:

```bash
PYTHONPATH=src python -m optimizer.dual_loop_main --config config/concurrent_cpu_silo.json
```

Install sysbench, `stdbuf` (coreutils), perf, and the repository's instrumented
TailBench/Silo first. Supply the configured model's API key in the environment.
OS writes and system counters need the same permissions as existing TuxBot runs.
**Review the knob list against your host before running:** the example's governors
are not supported on every CPU/driver. This feature does not implement kernel
capability discovery or make global OS writes safe for unrelated applications.

For the eight-knob experiment with the governor held fixed, see
`config/concurrent_cpu_silo_8knobs.json` and [the bart protocol and results](BART_KNOBS.md).
Its percentage ranges are hardware-adapted (45–100), not the paper's original
0–100. The validated remote protocol adds full-state restoration and readback
auditing beyond the normal entry point's cleanup.

The `benchmark` field is `multi`; `workloads` contains objects with:

- `name`: unique identifier starting with a letter, containing letters/digits/`_`/`-`.
- `benchmark`: `sysbench_cpu` or `silo`.
- `options`: workload-specific overrides. Top-level settings remain defaults.

CPU options: `sysbench_threads`, `sysbench_cpu_max_prime`, `sysbench_rate`,
`pin_to_cores`.

Silo options: `tailbench_root`, `tailbench_data_root`, `tailbench_qps`,
`tailbench_threads`, `tailbench_warmupreqs`, `tailbench_maxreqs`,
`tailbench_minsleepns`, `tailbench_metrics_interval_sec`,
`tailbench_silo_scale_factor`, `pin_to_cores`.

At most one Silo instance is supported because TailBench also uses shared files
in its work directory. Multiple CPU workloads are allowed. The top-level
`pin_to_cores` controls the shared system measurement; if children use different
CPU sets, set it to their union or leave it unset to measure the whole host.
The Silo reporting interval must be shorter than the window.

Arbitrary launch commands, monitoring/retriggering after tuning, and a
system-only-LLM observation toggle are not included in this step.

## Lifecycle and timing

1. `pre_execute()` starts all children concurrently and waits for their startup
   routines. Silo retains its existing warm-up procedure.
2. The dual loop measures baseline window 0 before sending tuning requests.
3. At a tuning window start the agents receive **previous completed** measurements.
   The next window then runs while their requests are pending. In in-window mode
   responses can change knobs during measurement; in outside-of-window mode the
   loop waits for responses and applies updates after measurement.
4. `BenchmarkManager.execute_window()` gives every child the same start/end times
   and monotonic deadline, submits their window methods to worker threads, and
   starts **one** shared power/CPU collection and **one** perf collection. Child
   system-collection methods are no-ops. It waits for the collectors and all
   children before combining their results.
5. `cleanup()` calls every child cleanup concurrently and waits for all results,
   including when one cleanup fails. Managed Silo cleanup targets its owned
   process group rather than killing unrelated matching Silo processes.

The new CPU implementation starts sysbench once with `--time=0 --events=0
--report-interval=1`. Its reader drains merged stdout/stderr continuously and
archives it. Window calls consume fresh interval reports, not a new process or a
final cumulative summary. Existing single-benchmark sysbench implementations are
unchanged.

Report end timestamps are assigned to `(window_start, window_end]`. CPU timestamps
are estimated from process launch plus sysbench's elapsed report time. Silo uses
its interval CSV timestamps (file mtime if absent). Managed Silo does not use the
legacy overlapping one-second lookahead or estimated-ROI log fallback. It
requires the instrumented interval CSV output. The pinned harness ignores
`TBENCH_OUTPUT_DIR`, so managed Silo runs in its isolated metrics directory using
an absolute executable path; this keeps its actual CSV output isolated too.

These are aligned **reporting** windows, not exact per-request attribution:
intervals can straddle boundaries, process-launch and sysbench timer origins can
differ slightly, and late/buffered reports may be unavailable when a window is
closed. A five-second window reduces neither buffering nor boundary ambiguity to
zero. Raw logs/CSVs remain intact; no output is truncated. Missing/invalid target
measurements fail the episode rather than inventing a zero reward. The shared
collector retains TuxBot's existing inner-window sampling delays.

## Objective and best-result tracking

The manager selects `optimization_metric=balanced_score`,
`optimization_goal=maximize`, and enables the pre-tuning baseline window. All
applications run together during that baseline, using the loop's initial knob
configuration (not necessarily untouched host defaults).

For each application, hold its first valid baseline fixed:

```text
cpu.normalized  = current events/second / baseline events/second
silo.normalized = baseline latency / current latency
balanced_score  = min(all normalized values)
```

A baseline score is 1. A score above 1 means every target improved; a regression
cannot be compensated by another application's large gain. This intentionally
optimizes the weakest relative result, not total throughput or an arithmetic
average. A single baseline window can be noisy; inspect repeated experiments and
raw per-application results rather than treating a small score gain as proof.

Silo's target retains the existing adapter's definition: **maximum interval
end-to-end p99 in the window**, not p99 over all requests in the window.

The existing dual loop compares each score with `best_reward`, snapshots the
associated `current_parameters` into `best_parameters`, sends the best value as
agent context, and saves it in history/results. It does not automatically apply
the stored best settings at each window. Outside-of-window history and best-result
tracking use the knobs captured before measurement, not updates applied after it.
In-window measurements may span several
configurations, so their recorded end-of-window knobs are not a clean causal
attribution. Use outside-of-window mode for simpler initial comparisons.

## Prompt

Both agents retain their role instructions, knob descriptions/ranges, strategy,
constraints, JSON output contract, and history format. Their task gains this
section (for the example configuration):

```text
TASK: Optimize OS parameters to MAXIMIZE balanced_score.
CONCURRENT WORKLOADS: Tune one shared OS configuration for 2 workloads.
All workloads run concurrently; a knob change may help one and hurt another.
- cpu (sysbench_cpu): MAXIMIZE cpu.throughput [events/second].
- silo (silo): MINIMIZE silo.latency_p99 [ms; maximum interval end-to-end p99].
Each target has a fixed baseline from window 0, measured with all workloads running before tuning.
For throughput, normalized = current / baseline. For latency, normalized = baseline / current.
MAXIMIZE balanced_score = MINIMUM of all workload normalized values (baseline score = 1).
A score > 1 means every target improved; gains in one workload cannot compensate for a regression in another.
Compare each raw target and normalized value in the history. Explain cross-workload trade-offs and prioritize the weakest normalized target.
```

Raw target values and normalized values are automatically added to both agents'
additional-metric lists, including when per-agent lists were configured. They
appear in current measurements and history using namespaced keys such as
`cpu.throughput`, `cpu.normalized`, `silo.latency_p99`, and `silo.normalized`.
Minimal-prompt mode also receives the workload task section. The structured
response format is unchanged: one set of knob updates plus reasoning. Count, names,
and targets are generated from the selected workload list; a single child receives
a SINGLE WORKLOAD task and only its own target. For multiple workloads, the
existing justification is asked to identify any considered parameter/value rejected
due to predicted harm to another workload, distinguish prediction from evidence,
and avoid inventing a trade-off. See [the solo comparison](INDIVIDUAL_TUNING.md).
The example uses `gemini-3-flash-preview` and `gemini-3.1-flash-lite-preview`;
the older `gemini-2.5-flash-lite` endpoint returned HTTP 404 for the test key.
The artifact's frozen default models remain unchanged.

## Results

Under `results_dir`:

- `<name>/metrics.jsonl`: one aggregate application record per completed window,
  including baseline, normalized result, and shared window timestamps.
- `system_metrics.jsonl`: one shared system record per completed window.
- `window_<n>_combined.json`: combined score, raw targets, ratios, and host metrics.
- Existing system/perf window files and optimizer history, including knob actions.
- CPU raw log/window reports and Silo interval CSV/raw logs in child directories.

Use a new results directory for each experiment; JSONL streams append. Existing
single-application plotting scripts are not automatically multi-application-aware.

### Remote smoke validation

Validated on `bart` with real sysbench CPU, a rebuilt pinned TailBench Silo,
shared socket CPU/perf collection, and Gemini responses from both agents:

- 45 targeted unit/regression tests passed on the remote host.
- Metrics-only test: two five-second windows, unchanged workload PIDs.
- Dual-loop test: baseline, two tuning windows, and one frozen window; two
  applied responses from each agent. This short run validates integration, not
  tuning quality or statistical significance.
- Workload cleanup and restoration of every original CPU governor were verified.
- Detailed results: `/work_dir/dual_smoke_c3vpnxud/` on `bart`.
- Remote runners: `/work_dir/metrics_smoke.py`, `/work_dir/dual_loop_smoke.py`.
  They use `/work_dir/venv` and `/work_dir/bin/perf`; the dual-loop runner reads
  the protected key file without logging its contents and restores governors in
  a `finally` block. Neither runner is needed for normal use of BenchmarkManager.

Unit tests (no benchmarks, root, or model calls):

```bash
PYTHONPATH=src pytest -q tests/test_benchmark_manager.py tests/test_perf_collection.py \
  tests/test_gist_prompt.py tests/test_dual_loop_measurement_attribution.py
```
