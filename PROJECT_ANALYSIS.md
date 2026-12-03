# TuxBot: implementation and benchmarking handoff

> Source inspection of commit `4af2f63dfbbb9507b7b5db21092c602df5c54532`.
> Intended as an onboarding reference for subsequent Pi sessions. This describes the checked-out implementation, not just the paper's intended design. No live tuning, database setup, or provider calls were performed. Findings marked **implementation caveat** are code-derived observations, not measured estimates of their effect on the paper results.

## 1. Executive summary

TuxBot (formerly SemaTune; both names remain in paths) is a **Python experiment harness that changes Linux OS controls while running real workloads**. The LLM is a parameter proposer, not an autonomous shell agent. Python collects measurements, builds prompts, validates returned values, applies approved controls, records histories, and computes comparisons offline.

The principal path is:

```text
JSON config + manifest overrides
    -> optimizer.main -> benchmark adapter + single/dual optimizer
    -> initialize selected OS controls
    -> execute workload windows
         + perf stat hardware/software counters
         + background /proc and sysfs samples
         + application-specific performance outputs
    -> build prompt from completed measurements/history
    -> Gemini or OpenRouter -> validated parameter suggestions
    -> ParameterManager writes kernel controls
    -> final LLM decision, then frozen measurement windows (selected methods)
    -> JSON history -> offline normalization/aggregation -> CSV/PDF/report
```

Most important interpretation rules:

1. **Collection, prompt visibility, optimization objective, and plotted metric are different things.** A system-only prompt can still have application latency recorded for evaluation. An IPC optimizer can be evaluated afterward using application p99 latency.
2. **Tuning measurements are not necessarily measurements of one configuration.** In-window updates can change controls several times during one aggregate window.
3. **“Stable” in plots usually means iterations 31–50, not universally a frozen runtime phase.** In particular, common MLOS baselines continue tuning for all 50 windows while TuxBot freezes after 30.
4. **Performance improvement is usually a ratio-based speedup, not latency reduction.** A change from 100 ms to 50 ms is reported as +100% improvement (2×), not a 100% latency reduction.
5. **Functional demonstrations, fresh claim reruns, response replay, and archived-paper plot regeneration are separate evidence paths.** They do not establish the same thing.
6. There are material implementation caveats: power/idle/load telemetry is not fully propagated into dual-loop prompts; value-only objective hiding retains a true-objective Top-N ranking; sampling windows differ by adapter; some archived plots preserve disclosed manual adjustments.

## 2. Read this code first

| Concern | Primary sources |
|---|---|
| Entry point / benchmark and optimizer construction | [`src/optimizer/main.py`](src/optimizer/main.py), especially `create_benchmark()` and `main()` |
| Config semantics / profiles / serialization | [`src/optimizer/config.py`](src/optimizer/config.py): `SimpleConfig`, `from_dict()`, `_apply_experiment_profile()`, `_resolve_llm_model_aliases()` |
| Single-agent and classical loop | [`src/optimizer/optimizer.py`](src/optimizer/optimizer.py): `run()`, `_run_in_window_mode()`, `_run_outside_window_mode()` |
| Actor–Speculator loop | [`src/optimizer/dual_loop_optimizer.py`](src/optimizer/dual_loop_optimizer.py): `run()`, `_execute_window_and_monitor()`, `_ensure_final_actor_before_stable()` |
| Shared OS telemetry | [`src/optimizer/benchmark.py`](src/optimizer/benchmark.py): `BenchmarkMetrics`, perf and system measurement helpers |
| LLM transport, prompt, parsing, replay | [`src/optimizer/tuners/llm.py`](src/optimizer/tuners/llm.py) |
| OS writes / known defaults / parameter metadata | [`src/optimizer/parameter_manager.py`](src/optimizer/parameter_manager.py) |
| Fresh experiment inventory and completion | [`reproduction/suite.py`](reproduction/suite.py), `reproduction/*manifest.json` |
| Main archived performance aggregation | [`scripts/plot_retry_aggregate_improvement.py`](scripts/plot_retry_aggregate_improvement.py), [`scripts/generate_full_performance_table.py`](scripts/generate_full_performance_table.py) |
| Provenance and known paper discrepancies | [`artifact/PAPER_CLAIMS_AND_PLOTS.md`](artifact/PAPER_CLAIMS_AND_PLOTS.md) |

`docs/COMPONENTS.md` is a useful broader source map. The authored runtime is under `src/optimizer/`; external benchmark sources belong under `deps/`. **In this checkout the four dependency submodule directories are empty**, so a fresh live run needs external setup/builds. The archived data tree is substantial (approximately 344 MiB), but is not a provisioned runtime environment.

## 3. Configuration and experiment lifecycle

### 3.1 Entry points and effective configuration

The usual entry point is `PYTHONPATH=src python -m optimizer.main -c <config.json>`. It supports `--tuner` and `--replay` overrides. For an LLM config with **both nonempty `llm_actor_model` and `llm_speculator_model`**, `SimpleConfig.from_dict()` marks `_explicit_dual_loop`, and `main.py` constructs `SimpleDualLoopOptimizer`. Otherwise it constructs a tuner and `SimpleOptimizer`.

`dual_loop_main.py` is a separate dual-specific entry point, but duplicates benchmark construction and does not cover all the same adapters (notably DCPerf). Prefer the common entry point when tracing the supported experiment workflow.

Configuration pitfalls:

- JSON two-element numeric lists become continuous-range tuples; strings/booleans remain categorical lists. A numeric categorical list of exactly two elements cannot be distinguished by this heuristic.
- `parameters_to_tune` filters tuner-visible ranges. `fixed_parameters` are applied alongside selected controls.
- The reproduction runner applies each job's `runtime_overrides` over its checked-in config (`suite.materialized_config()`). **Read the manifest and the materialized run config, not just the source JSON.** Some source configs retain older iteration budgets.
- Named experiment profiles and model aliases can further affect effective settings on load.
- `use_perf_stat` exists in config, but the inspected Sysbench, TailBench, and BenchBase execution paths call perf collection unconditionally; do not assume setting it false disables measurement.

### 3.2 Initialization and defaults

Both optimizers prepare the benchmark, initialize the selected controls using `get_selected_default_parameters()`, then merge fixed overrides. This is **not simply “leave the OS untouched.”** Base defaults include scheduler values such as 24,000,000 ns latency, 3,000,000 ns minimum granularity, 4,000,000 ns wakeup granularity, and 500,000 ns migration cost. The default map also contains P-state, C-state and network defaults. Newly added controls use live sysctl snapshots.

The dual optimizer optionally measures **iteration 0**, marked `pre_tuning_default_config`, before tuning. It defaults on for LLM configs and supplies an initial/default comparison in prompts. Iteration 0 is not part of the 1–30/31–50 plot ranges. The single optimizer's normal `run()` path does not make the equivalent extra baseline measurement despite the shared config flag.

### 3.3 Applying controls

`ParameterManager.set_parameters()` dispatches to named setters or registered scheduler paths. It supports scalar values and scoped values such as:

```json
{"max_perf_pct": {"value": 80, "cores": "0-9"}}
```

Controls include scheduler debugfs/sysctl settings, CPU frequency/governor/EPP and Intel P-state controls, turbo, cpuidle-state disabling, PM QoS, network busy-poll/budget settings, VM settings, and other sysctls. CPU-scoped and global controls must not be conflated: for example, a network sysctl is global even when applying it optionally rebinds NIC IRQs to benchmark cores. `bind_network_irqs` can disable that rebinding overhead.

**Implementation caveat:** multi-control application is sequential, not transactional. Earlier writes can succeed before a later setter fails; there is no all-or-nothing rollback in `set_parameters()`. The dual optimizer updates its cached `current_parameters` only on overall success. A failed application can therefore leave real host state different from the recorded cache. “parameters_applied” in timing records is often initially just `bool(response.parameters)`; check `parameters_applied_timestamp` and logs for actual success.

## 4. How OS metrics are gathered

### 4.1 Metric object and persistence

`BenchmarkMetrics` (`benchmark.py:77`) holds:

- Application `throughput`, `goodput`, `latency_avg`, `latency_p95`.
- Top-level optional package/DRAM power, four C-state percentages, and focused/socket-0 CPU loads.
- `extra_metrics`, including p99 latency, workload-specific values, perf counters, and a nested `system_metrics` object.

`get_metric(name)` checks a dataclass attribute first, then `extra_metrics`, returning `0.0` for an unknown extra metric. Consequently, “missing,” zero, and unavailable need careful interpretation. An existing optional top-level attribute with value `None` does **not** fall back to an identically named extra metric.

Typical window artifacts:

| File | Contents |
|---|---|
| `window_N_perf_stat.txt` | Raw perf stdout/stderr |
| `window_N_perf_info.json` | Parsed perf dictionary and nominal timing |
| `window_N_metrics.json` | Incrementally written power/idle/load samples |
| Adapter-specific window directory | Application output, e.g. `sysbench.log` or BenchBase summary JSON |
| `optimization_history_*.json` / `dual_loop_actor_speculator_*.json` | Effective config, parameter/reward history, metrics, timing, tokens, completion reason |

`_populate_system_metrics()` reads the sample and perf files, sets optional metric attributes, stores telemetry/timestamps under `extra_metrics['system_metrics']`, and flattens **perf counters only** into `extra_metrics`. Optimizers later move the nested object to the history entry's top-level `system_metrics` key.

### 4.2 perf stat

Sources: `benchmark.py:203–355`, `391–576`.

The harness starts a separate subprocess equivalent to:

```sh
sleep 1 && perf stat \
  -e task-clock,context-switches,cpu-migrations,page-faults,cycles,instructions,branches,branch-misses,cache-references,cache-misses \
  --timeout <milliseconds> --cpu <pin_to_cores>
# Without configured cores, use -a instead of --cpu.
```

- Collection is **system-wide on the selected logical CPUs**, not attached to the workload's PID/cgroup. It includes all activity on those CPUs, potentially PostgreSQL, interrupts, unrelated processes, and harness overhead.
- Nominal duration is `max(1, duration - 2)` seconds after a 1-second delay.
- `collect_perf_metrics()` returns immediately with process/file handles. `finalize_perf_metrics()` waits, closes, parses, and writes the JSON.
- The parser normalizes event names, reads numeric counters and human-readable comments, and derives IPC from `instructions / cycles` if no IPC comment exists.
- IPC from a comment can be rounded by perf; the fallback division has different precision.
- `cache_misses` is a **count**, not a miss rate. CPU load percentages, IPC and raw event counts have different units and normalization.
- For objectives `instructions_per_cycle` and `cache_misses`, a missing/nonfinite counter raises on the first failed window. Other objectives can continue with absent perf data.

**Implementation caveats:**

- The parser consumes human-readable perf output rather than a stable machine format. Commas are stripped as thousands separators; locale changes and scaled rates such as `K/sec`/`M/sec` are not properly normalized. Rate comments are parsed as their leading number.
- Saved perf times are predicted times, not timestamps captured from actual perf execution.
- Hardware support, kernel-matching perf tools, permissions, and counter multiplexing matter. The code does not establish that all requested events ran continuously or reject all partially unsupported measurements.
- Short windows still enforce a 1-second perf delay and minimum 1-second collection; timing assumptions are not the same as the special short-window system sampler.

### 4.3 Power: Intel RAPL

Sources: `_read_rapl_socket_energy()`, `_read_rapl_dram_energy()`, `_collect_system_metrics_thread()`.

- Reads `/sys/class/powercap/intel-rapl/intel-rapl:*/name` to locate `package-0`, then `energy_uj`.
- Finds that package's `dram` subdomain for DRAM energy.
- Takes two cumulative readings separated by a nominal one-second sleep.
- Computes `W = delta_energy_uj / 1,000,000 / 1.0` and arithmetic-means available samples per window.
- Missing RAPL domains/access produce `None`, not a synthetic power estimate.

**Implementation caveat:** this is socket-0 package/DRAM power, not whole-machine power, not per-process energy, and not necessarily the socket running every benchmark thread. Actual elapsed time includes sysfs-reading overhead but the divisor stays 1.0 seconds. Counter wrap handling uses only the second reading instead of `max_energy_range_uj - old + new`, so a wrapped sample is inaccurate.

### 4.4 C-state residency

Reads `cpuN/cpuidle/state*/{name,time}` under `/sys/devices/system/cpu/`, summing cumulative microseconds across the configured logical CPUs (all CPUs if no filter). For each sample it computes state deltas and:

```text
state_pct = 100 * state_delta / sum(all idle-state deltas)
```

It exports `POLL`, `C1`, `C1E`, and `C6` by exact name.

**Important:** these are shares **among observed idle-state time**, not shares of total wall-clock capacity. Active C0 is absent. A CPU can spend little time idle while C6 accounts for almost all of that idle time. Other state names may contribute to the denominator without having an exported field, and platform-specific names may yield missing exported values.

### 4.5 CPU utilization

Reads per-logical-CPU cumulative counters from `/proc/stat`: user, nice, system, idle, iowait, irq, softirq. Between readings:

```text
util_pct = 100 * (1 - delta_idle / delta_total)
```

The result is an unweighted arithmetic mean across eligible CPUs:

- `cpu_load_cores_pct`: configured CPUs only; stays `None` without `pin_to_cores`.
- `cpu_load_socket0_pct`: CPUs whose `topology/physical_package_id` equals 0.

**Implementation caveat:** iowait is included in total but not idle, so this convention counts it as busy. Steal/guest fields are not included. CPU numbers here identify logical CPUs, not necessarily physical cores.

### 4.6 Sampling schedule and synchronization

`start_system_measurement()` creates a **daemon thread per window**, without returning a join handle. For duration >3 s it waits 1 s, collects approximately `duration-2` one-second samples, and stops around the final 1-second buffer. For duration <=3 s it uses a 0.2-second initial delay, no final buffer, and at least one one-second sample. Fields are averaged over non-`None` values independently.

The sampler rewrites its JSON incrementally; readers are not protected by an atomic rename or thread join. Adapters rely on timing/slack. There is therefore a possible race with an incomplete write or a still-running sampler. `collection_end_time` is a nominal end, not a measured timestamp of its last sample.

### 4.7 Adapter-specific alignment: do not assume one universal window

| Adapter | Actual execution and application measurements | OS telemetry alignment |
|---|---|---|
| **Sysbench** | New process each window. For long windows it waits 1 s and runs Sysbench for `duration-2` seconds, then adds buffer/slack. Final summary parsing. | System sampler starts before the initial delay. Perf is started **after** Sysbench launches, and adds its own 1-second delay. Thus perf starts roughly at window +2 s and can extend beyond the workload's requested runtime. |
| **BenchBase** | New JVM execution each window; per-window XML and summary JSON. Setup/create/load precede execution. Timeouts/nonzero exits have a bounded retry. | System sampler starts before JVM launch. Execution sleeps 2 s before calling perf with `duration-2`; perf adds another 1 s and subtracts another 2 s internally (nominally start +3 s, duration `duration-4` for sufficiently long windows). Not the same interval as the power sampler. |
| **TailBench** | Application starts once in `pre_execute()`; each window samples a continuously running workload. Reads timestamped interval CSVs, with log fallback. | Perf and system sampling start around the window start. Application selection includes an end +1 s allowance for output timing. Adjacent windows can include overlapping interval endpoints. |
| **Mutilate/Memcached** | Local Memcached plus remote client coordinated by stage messages. Returned client samples are validated and averaged. | **Implementation defect:** `execute_window()` calls `collect_perf_metrics()` but discards its handles and never calls `finalize_perf_metrics()`. Normal execution does not persist fresh parsed perf JSON, so prompt/objective perf data is missing (or potentially stale if reusing a directory). |
| **DCPerf Spark** | Adapter starts a run-to-completion benchmark execution per call, ignores the requested window duration, and parses final queries/hour and query runtime results. | Starts telemetry against `max_runtime`, then manually terminates perf when execution ends. Like Mutilate, it does not call the shared perf finalizer/write parsed perf JSON. Its daemon system sampler is not explicitly stopped when the workload ends. Shared config contains online-mode controls, but do not infer a working continuous implementation from those fields alone. |

Sources: `benchmarks/sysbench.py:258+`, `benchbase.py:201+`, `tailbench.py:772+`, `mutilate_benchmark.py:295+`, `dcperf.py:208+`.

## 5. How application performance is measured

OS counters are diagnostic or surrogate signals; workload adapters produce the actual application outcomes.

- **Sysbench OLTP:** parses transaction and query rates plus average and p99 latency from the final `SQL statistics`/latency summary. OLTP `throughput` is query rate (QPS), while `goodput` is transaction rate (TPS); they are not interchangeable. CPU and other variants have their own events/operations parsing. The command requests `--percentile=99`; a reported p95 field can remain at its default zero. **OLTP client pinning is hardcoded to `10-19`**, overriding configured `pin_to_cores`; perf/system filtering still follows config (commonly `0-9`). This is consistent with a split server/client experiment only when PostgreSQL placement is separately prepared correctly.
- **BenchBase:** reads `*.summary.json`, maps throughput/goodput and latency distributions, converts microseconds to milliseconds for canonical latency fields, and retains raw `p_99_latency` in microseconds alongside `latency_p99` in milliseconds.
- **TailBench:** consumes modified benchmark interval output. Mean latency is request-count weighted. **Window p50/p95/p99 are the maximum interval percentile**, not percentiles recomputed from all requests in the window. Throughput averages supplied interval rates or uses total requests divided by interval count × interval seconds. Goodput assumes every completed request succeeded. No-data paths can return zeros, which are not necessarily treated as invalid upstream.
- **Mutilate:** requires finite positive avg/p95/p99/throughput samples, drops invalid samples, and fails when none remain. Converts microseconds to milliseconds and arithmetic-means sample percentiles and throughput. A mean of sample p99 values is not a pooled request p99.
- **Spark:** throughput is queries/hour, so the shared “requests/second” field comment is not a universal unit guarantee.

When comparing benchmark families, compare **normalized per-workload factors**, not raw latencies or throughput values. Even “p99” has different aggregation semantics across adapters.

## 6. How LLMs are called

### 6.1 Models, credentials and transport

Sources: `tuners/llm.py:91–245`, `2018–2276`; [`model_versions.py`](src/optimizer/model_versions.py).

Default frozen identifiers are Actor `gemini-2.5-flash`, Speculator `gemini-2.5-flash-lite`, temperature 0.7. Exact effective config takes precedence. For example, reduced Functional configs use Flash-Lite for **both** roles; they are not the same model experiment as the paper-style configs.

Backend routing is by string prefix:

- Model starts with `gemini-`: `google.genai.Client`, `client.models.generate_content(model=..., contents=..., config=...)`.
- Anything else: OpenAI-compatible SDK directed at `https://openrouter.ai/api/v1`, calling chat completions.

Credentials come exclusively from `GEMINI_API_KEY` or `OPENROUTER_API_KEY`. Legacy key config fields remain for deserialization but are not runtime credential sources. Key whitespace is normalized. Do not print environment credentials during debugging.

Ordinary requests default to up to 10 attempts with 1-second fixed backoff; the ordinary per-attempt timeout defaults to SDK behavior. Final freeze and gist requests have separate defaults of 3 attempts and 240 seconds per attempt. Repeated timeouts and exhausted non-200 responses propagate as fatal LLM errors; other exhausted failures can turn into empty/no-op `TunerResponse`s.

Calls use structured JSON output where available. Gemini gets `response_mime_type='application/json'` and a response schema. OpenRouter gets `response_format` of type `json_schema` with `strict: false`.

**Implementation caveat:** Gemini's configured thinking level/budget is only explicitly supplied when JSON MIME mode is **not** active. Normal tuning usually builds a schema, so the settings do not directly enforce a thinking budget on that path; the Actor is a role/model distinction, not proof of the configured token budget being used.

### 6.2 Prompt contents and state

The normal prompt includes:

- Linux tuning expert role and Actor/Speculator instructions.
- Objective and direction, optional constraints.
- Tunable parameter types, ranges, descriptions, per-core markers, fixed controls.
- Exploration/exploitation instructions, optionally “explore until final call.”
- Optional `previous_run_gist` used as an initialization prior.
- Completed trial parameters/rewards and configured extra metrics.
- A Top-3 configuration summary, except where full hiding/minimal mode disables it.

The workload description and dependency feature flags in `llm.py` are off by default. There is no automatic inference that all collected telemetry is sent to the model.

Normal calls rebuild the prompt as a list of strings; they do not use a persistent provider-side chat session. In dual mode, history is supplied explicitly. Actor responses advance `baseline_index`; formatting retains the last 10 “compressed” entries plus all recent entries. “Compressed” is a history-selection boundary, not a separate LLM compression operation. Minimal-prompt mode is different and can include unbounded raw conversation.

`aggregation_interval_s` is primarily a **prompt hint computed from elapsed request times**, or a configured override. It does not cause telemetry to be recomputed over that exact interval. A continuously resubmitted Speculator often sees the same last completed window repeatedly.

### 6.3 Objective visibility: direct, IPC and system signals

Relevant controls include `optimization_metric`, `optimization_goal`, `llm_additional_metrics`, per-role additional metric lists, `use_indirect_optimization`, `llm_hide_primary_metric_value`, `llm_hide_primary_metric`, and `llm_speculator_hide_primary_metric`.

- **App:** typically minimizes `latency_p99` and exposes the observed outcome.
- **IPC:** can change the optimization objective itself to maximize `instructions_per_cycle`. Evaluation scripts can still judge application latency.
- **System / indirect:** can retain latency as the recorded/evaluated objective while hiding its numeric value and providing OS signals.
- Prompt wording also differs between signature comparison, plain indirect evidence, and dump-only metric lists. Directory names are not a sufficient specification.

Two important caveats verified against the current code:

1. **Power/idle/load propagation gap.** `_populate_system_metrics()` places those values in top-level `BenchmarkMetrics` attributes and nested `system_metrics`, not flattened extras. Both optimizers' history `metrics` dictionaries serialize the four app fields plus extras, leaving these telemetry values only under the separate `system_metrics` key. Dual `_get_metrics_from_history()` reconstructs only `metrics` and never restores those attributes. `_format_history_entry()` also looks only in `entry['metrics']`. Thus a dual config listing package power, C-state shares and CPU load does **not normally deliver those measured values in subsequent prompts**, although perf metrics survive via flattened extras. Single direct calls can see the original attributes, but history/final reconstructed calls have a similar gap. Inspect exact API logs before assuming all configured system signals reached the model.
2. **Value-only hiding is not objective-independent optimization.** `_get_top_n_summary()` sorts by real reward and is disabled only for full primary-metric hiding or minimal mode—not `llm_hide_primary_metric_value` or indirect-value hiding. A System config with value-only hiding can therefore get ranked best configurations selected using the supposedly hidden application objective, with numeric values replaced by `HIDDEN`. This leaks ordinal objective information. The inspected common `sematune_system.json` has precisely this value-only policy. This caveat concerns the current runtime; historical runs need their historical prompts/configs checked separately.

Also, latest additional-metric formatting suppresses zero values while history formatting retains non-`None` zeros. Absence from the latest prompt is not proof a metric was not collected.

### 6.4 Returned values and safety boundary

`_build_response_schema()` declares allowed property names/types and string enums, optionally `justification`. Numeric bounds are enforced by parsing, not encoded as schema min/max. All parameter properties are not universally required.

`_parse_structured_response()` drops unknown names, validates categoricals, converts numeric values to integers, clamps them to configured bounds, and returns warnings. A text `Analysis:` / `Config:` fallback is supported. Returned `TunerResponse` includes parameters, justification, token usage and response time. An incomplete ordinary response can represent a delta; dual application preserves existing other tunables. Trimming has a stricter complete-candidate contract and a malformed-candidate retry.

The LLM does **not** get arbitrary command execution through this normal path. Python dispatches named, implemented controls. Range validation still does not guarantee a combination is operationally safe or that all writes succeed.

### 6.5 Async dispatch and freeze semantics

**Single loop:** outside-of-window mode executes and records a window, then calls the tuner synchronously for the next one. In-window mode uses an executor and polls pending requests while the workload runs. Continuous application can resubmit requests immediately.

**Dual loop:** two `LLMTuner` instances with separate executors (32 Speculator workers, one Actor worker):

1. At tuning-window start, submit a fresh Speculator request using the previous completed measurement/history.
2. Submit an Actor request if no Actor is still processing (subject to final-only/final-gate options).
3. In-window mode polls every 0.1 seconds and applies available responses. If both are ready, the loop checks Speculator first, Actor second; this is not a general timestamp-ordered arbitration scheme.
4. A slow older Speculator request is dropped from the active slot and its eventual response ignored. `Future.cancel()` does not cancel an already running provider request; ignored work can still cost money.
5. With `continuous_apply`, another Speculator request is launched immediately after an applied response, typically before a new measurement has finished.
6. Outside-of-window dual mode still dispatches at window start and waits afterward for both responses; it is not the same request timing as the single synchronous loop.

For the final-gated profiles, after the last tuning measurement the optimizer refreshes the Actor request **with that last measurement included**, waits, applies its chosen freeze config, and only then executes post-tuning windows. The analogous single freeze flag refreshes its final decision. Freeze is an explicit LLM choice, **not an automatic restore of `best_parameters`**. `best_reward` is a best single observed value, not the offline stable-phase aggregate.

**Implementation caveat:** current history rows record the end-of-window parameter cache. Measurements may cover several settings; best-parameter attribution can be approximate. Timing records and application timestamps are essential for reconstructing this.

### 6.6 Extra calls, logs, tokens and replay

- End-of-run `_finish()` can issue a **gist generation call**, separate from tuning/freeze. Include it when estimating paid requests. Runs can save `optimizer_gist` and raw gist output.
- API logging normally writes exact prompt/config/response files `llm_api_<role>_<timestamp>.txt`; configs can disable it. These logs contain potentially sensitive experiment context even though credentials are not intentionally part of the prompt.
- `token_bookkeeping.py` normalizes input/output/thinking/cache counts and computes billable totals, including inferred thinking tokens where only API totals reveal them. Timing records identify roles and phases; continuous Speculator calls can appear in `metrics.all_quick_tuner_timings`.
- API `response_time` measures the successful backend attempt, while optimizer timing can include preparation, retry/backoff and scheduling. Neither is just network transit time.
- `llm_replay_file` bypasses client creation/provider requests and returns recorded, role-aware responses, optionally sleeping recorded response durations. New traces distinguish quick, reasoning and final reasoning responses. **Replay reruns real workloads and host writes; it is not a harmless JSON-only playback**, and recommendations do not adapt to newly measured host performance.

## 7. Other tuners and memory

### 7.1 Baselines and trimming

`main_helpers.py` constructs Fixed, MLOS, Bayesian/SMAC3, DQN and tabular Q-learning tuners. Fixed is the control configuration; MLOS and Bayesian are classical search baselines, not LLM calls.

`MLOSTuner` uses `ConfigSpace` and MLOS `SmacOptimizer`, does manual random initialization, registers configuration/score observations, negates maximize objectives because MLOS minimizes, then calls blocking `suggest()`. There is no per-suggestion timeout on that direct call. High-dimensional stalls are explicitly why fresh reproduction excludes Trim/MLOS at 41 knobs.

“TuxBot-Trim” commonly means **LLM search-space trimming followed by MLOS**, not simply the Actor–Speculator optimizer with fewer prompt tokens. `LLMTrimmingTuner` inherits the provider path, evolves effective ranges within original bounds, can eliminate parameters at fixed values, validates full candidates, and hands ranges to the main tuner. Check `tuner_type`, `trimming_enabled`, `trimming_cycles`, and strategy in the actual config.

Constraints are also mode-dependent: the single loop computes a fixed 10× violation penalty (minimize multiplies, maximize divides; special zero cases). Outside-window LLM runs skip numeric penalization and communicate constraints semantically; the in-window branch does not have the same exemption. The dual loop records the raw objective and relies on prompt semantics rather than that numeric penalty. Do not assume rewards are comparable constraint-aware utilities across modes. Main selected latency configs have no active constraint.

### 7.2 Cross-run memory is mostly an offline pipeline

`memory/redaction.py`, `summary.py`, and `store.py` sanitize histories, generate structured summaries, embed documents, and store/query persistent Chroma collections. Default summary model is Flash-Lite; embeddings use `gemini-embedding-001`, dimension 768. Initial-state anchors resolve to full redacted histories or summary documents; retrieval can return Top-K hits and attached summary text.

The online LLM prompt accepts `previous_run_gist`, and archived memory runs carry it. **The main optimizer entry points do not automatically query Chroma on every run.** Treat retrieval preparation/injection as a separate pipeline rather than assume enabling a generic memory flag makes it happen. Summary generation and embedding are additional provider calls distinct from optimization requests and their token accounting.

## 8. How performance improvement is benchmarked

### 8.1 Four different workflows

| Workflow | What it validates | What it does not validate |
|---|---|---|
| Reduced Functional (`functional_example/run.sh`) | 14 tuner/signal paths end to end; real-provider mode exercises live LLM integration; restoration evidence | Exact paper percentages, paper budgets or model roles |
| Fresh reproduction (`reproduction/reproduce_claims.sh`) | Selected live workload/LLM runs, strict completion and direction of C1–C4 | Exact five-repeat paper reproduction by default |
| Provider-response replay (`reproduction/replay_claims.sh`) | Workload/control/runtime behavior using recorded decisions | Provider availability, generation quality or adaptive behavior on this new host |
| Archived plot regeneration (`scripts/artifact_plots/`) | Recomputing numerical outputs from retained histories/provenance | New empirical validation on the current machine |

Reduced Functional suite: 5 tuning + 5 measurement windows, 10 seconds/window, with shortened quick mode supported. Common paper-style TuxBot Sysbench config: 30 tuning + 20 frozen windows, 5 seconds/window. Do not extrapolate a Functional gain as a paper claim.

Fresh claim tiers documented in manifests are base **21 configurations**, extended **60**, full **164**. Base uses Silo, TPC-C and Sysbench OLTP-RW; full expands Plot 6/7 coverage to 11 selected workloads. Each fresh tier is one repetition; full paper aggregates use five repetitions on the paper workload sets. Read the manifests for the current exact selection and overrides.

### 8.2 What “tuning” and “stable” mean

Main performance plots select numerical iteration ranges:

```text
tuning: 1–30 inclusive
stable: 31–50 inclusive
```

For common TuxBot configs, those align with 30 tuning + 20 `post_tuning_phase` frozen windows. **For common MLOS and Trim configurations, `max_iterations=50`, `post_tuning_windows=0`: iterations 31–50 still perform search.** This is intentional in the retained baseline names such as `mlos_50_tuning_only`. Plot labels do not change runtime behavior. Fresh completion contracts explicitly allow this distinction.

Equal window counts are not equal action counts, LLM-call counts, tuning wall time, or compute budgets. Outside-window model/optimizer calls add pauses; dual continuous mode can use many suggestions per window. Report both performance and cost/timing when evaluating these tradeoffs.

### 8.3 Per-window values and per-run phase means

Archived helpers select the requested metric from `raw_metric_value`, then `metrics[metric]`, then suitable system fields/aliases, then reward. They exclude explicit failure/incomplete markers but permit legacy histories with no completion marker. A phase value is the **arithmetic mean of available selected window values**, not a minimum, last value, best reward, or pooled request p99.

The main plot discovers the evaluation metric/goal from the **Fixed workload baseline**, allowing IPC/cache tuning runs to be judged using application latency. This is why a high-IPC configuration can still be plotted as poor application performance.

Archived selection is relatively permissive: a phase can have missing windows and still produce a mean. Fresh `suite.result_satisfies_completion()` is stricter: exact numbered window count, phase flags, finite metrics/rewards, nonempty parameter objects, successful reason, and optional required dual mode/gist. Completion still does not prove every parameter write succeeded, metric quality, or correct experimental placement; finite zeros can satisfy some contracts.

### 8.4 Normalization and aggregation formulas

For phase mean `D` from Fixed and `T` from a candidate:

```text
maximize objective: F = T / D
minimize objective: F = D / T
improvement_pct = (F - 1) * 100
```

Positive finite factors are required by ratio/geometric aggregation. Example: Fixed p99 100 ms, candidate p99 80 ms -> factor 1.25 -> **+25% improvement**, while latency reduction is only 20%.

The main archived aggregate path (`plot_retry_aggregate_improvement.py:544–780`) does:

1. Compute each run's arithmetic mean in the selected phase.
2. Pair Fixed run `r` with candidate run `r` by sorted history-file order, using the smaller count. This is ordering-based pairing, not an explicit shared run-ID join.
3. Convert each workload pair to a positive normalized factor.
4. For each repetition index, geometric-mean factors across included workloads:
   `G_r = exp(mean_w(log(F_w,r)))`.
5. Convert `G_r` to percent; report arithmetic mean of those repetition-level percentages and **sample standard deviation** as symmetric error.

Thus archived error bars are not 95% confidence intervals. Missing runs/workloads can change the aggregate; the subset can be `common` or `union`, and wrappers use explicit exclusions and counts. “No catastrophic” generally excludes the entire Xapian and Memcached workloads, not just slow individual samples.

The scoped fresh `reproduction/plot_claims.py` reads exact completed jobs, averages windows 1–30 and 31–50, computes per-workload latency factors, then geometric-means across the selected workloads. It is a one-repeat latency-specific report (its factor code directly uses Fixed/candidate), not a universal throughput aggregator.

### 8.5 Claim pass conditions

The fresh C1–C4 report checks direction, not equality to accepted-paper percentages:

| Claim | Fresh factor / condition |
|---|---|
| C1 | App TuxBot / Fixed stable aggregate > 1 |
| C2 | App TuxBot normalized aggregate / MLOS-App normalized aggregate > 1 |
| C3 | System TuxBot normalized aggregate / MLOS-App normalized aggregate > 1 |
| C4 | 41-knob TuxBot / Fixed stable aggregate > 1 |

C2/C3 divide normalized factors; for minimize latency that corresponds to the baseline's latency relative to TuxBot's. Reports distinguish complete evidence from consistent/divergent observations. A generated PDF alone is not a success criterion.

Fresh Plot 10 uses TuxBot 2/8/16/41 knobs, Trim and MLOS 2/8/16. Missing 41-knob baseline positions remain empty, not fabricated. Archived scaling has a different, broader count set.

### 8.6 Robustness, cost and response latency

**Robustness (`scripts/robustness_helpers.py`):**

- For each Fixed/run pair, use that Fixed run's tuning-phase mean as the reference.
- Compute fraction of candidate windows worse than the reference (strict comparison).
- Compute sample standard deviation of window values divided by absolute Fixed mean ×100.
- Aggregate each statistic across workloads as `100 * (geomean(1 + statistic/100) - 1)`.
- “P50” and “P10” refer to percentiles of repetition-level aggregated bad-window rates, **not p50/p10 request latency**. Variability is averaged across repetitions. Error bars use repetition-level sample SD.

**Cost (`scripts/cost_helpers.py`, `scripts/plot_dual_vs_single_cost.py`):** derives role/model usage from logs or histories and prices input and billable output tokens using `scripts/model_pricing.json`. Thinking counts are treated as output-priced. History-only accounting may miss discarded requests/retries, and the legacy cost extraction path does not cover every newer final-freeze timing key. Distinguish provider invoices, recorded successful requests, reconstructed token costs and published display constants.

**Response-latency table:** `scripts/measure_replayed_tuner_latency_by_params.py` replays archived prompt contexts **against live APIs**—despite “replayed” in its name. It is not the same as the offline `llm_replay_file` path. Standard artifact plotting reuses and validates `paper_evaluation_plots/latency_by_params.csv`. Table provenance includes an 8-knob reasoning substitution from a 16-knob Silo history and separate MLOS timing runs; see the claims map.

The separate `functional_example/sysbench_paper_suite.py` also computes independent bootstrap intervals from window samples (4,000 resamples). Those window-bootstrap intervals are not the same uncertainty estimate as archived cross-run SD, and should not be presented as independent multi-run confidence without considering temporal correlation.

## 9. Archived results and provenance limitations

Treat [`artifact/PAPER_CLAIMS_AND_PLOTS.md`](artifact/PAPER_CLAIMS_AND_PLOTS.md) as the detailed provenance ledger. Its statements about prior audits are retained documentation, not audits rerun in this analysis.

Notable disclosed differences:

- **Plot 7:** current wrapper uses five recovered measured Twitter/System histories rather than the historical synthetic “Twitter IPC +5 percentage points” proxy. Canonical directory resolution also avoids misplaced ` copy` backups.
- **Plot 8:** original sampled per-session cost CSV is missing. `artifact/reference_data/dual_vs_single_costs.csv` reconstructs displayed paper totals from the manuscript and labels that provenance. These are not fresh measured invoices.
- **Plot 9:** a 12-workload reference figure versus Xapian-excluded prose produces different robustness statistics. Workload-set choice, not just random noise, explains the mismatch.
- **Plot 10:** `scripts/plot_ablation_param_aggregate.py` preserves explicit paper-reproduction adjustments: Trim +5%/+7% overrides at 1/2 knobs, -20 percentage points on 41-knob Silo Trim, and a +3-point TPC-C Trim fallback. The script exposes `--measured-trim-only` for excluding these adjustments. **Do not treat default archived Plot 10 output as an unmodified raw-data estimate.**
- **Plot 11:** a missing Sysbench App/no-memory series is sourced from the regular App experiment baseline; Top-1/Top-3 memory values remain history-derived.
- Neighboring CSVs can be stale or represent different workload sets. Reference PDFs, current generated CSVs, exact input manifest, and accepted-paper text are distinct artifacts.

Inspect `artifact/paper_plot_inputs.json`, checksums, `THIRD_PARTY_MODIFICATIONS.md`, and validation profiles before asserting exact reproduction. The documentation distinguishes a measured profile from stricter accepted-paper checks; matching a measured profile is not proof that every accepted-paper value matches exactly.

## 10. Safety and practical onboarding

### 10.1 Do not casually execute the benchmark suite

Live runs can change global scheduler/network/VM controls, per-core power/idle controls and IRQ affinities, kill/restart workload processes, and recreate database tables. Use a dedicated disposable bare-metal machine/database. Permissions and kernel/hardware support are part of the experiment.

The optimizers' own finish routines reset selected controls to their known defaults and clean benchmark resources. **That is not equivalent to restoring every original host byte.** The outer Functional/reproduction workflow uses [`functional_example/host_state_guard.py`](functional_example/host_state_guard.py) to snapshot a whitelist, restore in a dependency-aware order, and verify restoration. Inspect `restoration_report.json`; never equate runtime exit alone with safe restoration. Interruptions, failed writes, lingering provider threads and unguarded direct entry points need special care.

### 10.2 Good starting commands for another Pi session

Read-only source orientation:

```sh
git status --short
rg -n '^    def |^class ' src/optimizer/{benchmark,optimizer,dual_loop_optimizer}.py
rg -n 'optimization_metric|llm_hide_primary|llm_.*additional_metrics|window_duration|runtime_overrides' \
  reproduction/claim_manifest.json reproduction/configs/common/sysbench_oltp_rw_hi_p99/*.json
```

Documented **dry-run** plans (after reviewing their scripts/environment requirements):

```sh
functional_example/run.sh --dry-run
reproduction/reproduce_claims.sh --dry-run
reproduction/reproduce_claims.sh --dry-run --extended
```

Safe targeted parser tests used in this analysis:

```sh
PYTHONPATH=src python -m pytest -q tests/test_perf_collection.py
```

Do **not** blindly run all tests: `tests/test_parameter_manager.py` contains real host-writing tests. `tests/README.md` primarily describes those older privileged tests and is not an exhaustive guide to the newer suite.

### 10.3 Debugging checklist

If a result or signal seems suspicious:

1. Read the **materialized** config, runtime overrides, model IDs, mode and replay setting.
2. Verify completion reason, exact iteration range, and whether “stable” was frozen for that method.
3. Check application logs for valid nonzero measurements and correct units/percentile definition.
4. Check raw perf output for permissions, unsupported events, scaled units and kernel compatibility.
5. Verify affinity of the actual server/client, not just the `pin_to_cores` JSON field.
6. Compare nominal perf/system/app timing; check all parameter application timestamps.
7. Read exact API prompts: were the intended metrics actually present, and was hidden-objective ranking exposed?
8. Confirm the freeze request saw the last tuning window and successfully applied a nonempty config.
9. Read generated CSV inputs/workload counts and plot adjustment options before trusting the chart.
10. Confirm restoration verification and separate successful-request token totals from total provider spend.

## 11. Verification performed and remaining uncertainty

Performed without provider calls or kernel writes:

- Read runtime, metric collectors, principal adapters, prompt/transport/parsing/replay, parameter application, memory, representative configs, reproduction contracts, plot formulas and provenance notes.
- Inspected an archived memory history's structure and confirmed a supplied previous-run gist.
- `PYTHONPATH=src python -m pytest -q tests/test_perf_collection.py`: **3 passed**. These tests mock processes/use toy perf data; they do not validate hardware counters on this host.
- Pure in-memory assertions confirmed that dual history reconstruction loses the package-power attribute, and that value-only hiding still returns Top-N configurations ordered by real objective reward.
- Attempted the perf tests together with `tests/test_model_versions.py`; collection of the model test failed because the installed environment lacks `google.genai` (imported through the memory package). Reran the isolated perf tests successfully. No packages were installed.

Not performed: live LLM generation, live OS writes, privileged/full test suite, database workloads, fresh performance reruns, archived plot regeneration/claim validation, or visual inspection of reference PDFs. Therefore this document establishes implementation behavior and methodological caveats—not the numerical size of any resulting bias or independent confirmation of published gains.

### Highest-value follow-up investigations

1. Audit exact System-mode prompts for missing power/load/idle data and hidden-objective Top-N leakage before drawing “system-only” conclusions.
2. Align collection intervals with actual workload execution and repair Mutilate/DCPerf perf finalization before new counter-driven experiments.
3. Compare methods with explicitly declared frozen-vs-searching late phases and action/time/cost budgets.
4. For new empirical claims, use measured-only plotting paths, explicit workload/run identities, fresh repetitions and complete host restoration evidence.

## 12. Coordinated multi-application extension (implementation-only handoff)

New code is isolated under [`src/extension`](src/extension/README.md). This section supplements, rather than revises, the legacy findings above. **No extension tests, benchmarks, tuning runs, privileged writes, cgroup creation, or API calls were executed.** The earlier verification reported in §11 predates this implementation and is not evidence for it.

### Integration and scopes

- The existing dual-loop constructor has opt-in `_extension_runtime` dependency injection for its parameter manager and quick/reasoning tuner class; scoped startup also bypasses legacy host-default discovery. Without it, the original path is unchanged. All added functions/classes live under `src/extension`; legacy edits are marked `EXTENSION`.
- `ScopedController` reuses Actor/Speculator dispatch, wait/final-freeze behavior and history persistence. It supplies a premeasured baseline, strict scoped actuation, complete-window error propagation, sustained-regression flags and joined provider shutdown. The initial runner deliberately uses outside-window writes.
- The legacy flat parameter schema is empty for extension sessions, preventing legacy default initialization/reset from gaining host authority. Nested application/host schemas, raw snapshots, readback, dependency-aware P-state updates, and failed-partial-write recovery are handled by `Actuator`. A poisoned actuator refuses further writes after failed rollback. The runner, not each independent controller, owns final restoration.
- `ScopedTuner` retains original provider transport/retries/logging/tokens, but overrides role prompts, observation context and structured parsing. It disables scalar Top-N summaries and paid end-of-run gists. Legacy scalar best-reward fields are only scheduler compatibility artifacts, not a multi-objective ranking or evaluation result.
- Independent mode creates two isolated instances of the same controller in one experiment process. Each receives one application's context, cgroup schema/history and updates only that cgroup. Other-app measurements/objectives and shared-host telemetry/schema are filtered out before model context construction. Coordinated mode sees both applications plus approved host controls. Tuners do not communicate.

### Measurement association and lifecycle

- Legacy benchmark rewards are session-level scalars and cannot identify two co-located objectives. `Application` associates ID, metric/direction, median-of-three concurrent default baseline, bound, priority and improvement factor. Explicit bounds and baseline-relative experimental regression are separate fields.
- `Windows` executes a single common interval, records cgroup counter endpoints/pressure, reuses existing perf/system collectors once, and calls both metric readers with identical explicit endpoints. `WindowBroker` rendezvous synchronizes the independent controllers; `View` projects the full result into either a private or coordinated observation. Missing/nonpositive/nonfinite metrics fail rather than using `BenchmarkMetrics.get_metric`'s zero fallback.
- The provided `extension.tailbench` bridge reuses existing TailBench startup, interval parser and aggregation for Silo and img-dnn. Unlike the legacy window path, it requires timestamped CSVs selected in `[start,end)` without overlapping end slack or mtime/log fallback. Its p99 remains maximum-of-interval-p99, and baseline is median-of-three window summaries, **not pooled p99**. Paths, offered loads, timestamp conventions and datasets need dedicated-machine validation.
- Fresh cgroups beneath an existing empty delegated v2 parent cover normal workload descendants by placing the launcher before exec. Initial CPU controls are `cpu.weight`/fixed-period `cpu.max`; soft `memory.high` is opt-in with operator-safe bounds. Hard OOM limits, cpuset hierarchy management and unverified device-specific I/O controls are not exposed.
- `extension.runner` prepares default/no-tuner, independent, and coordinated modes. An explicit execution flag plus operator default-state attestation gate live execution. It captures initial state, waits for workload readiness/warmup, measures three co-located baseline windows, runs tuning/frozen windows, terminates workload descendants, restores raw values, and reports cleanup/restoration errors. SIGKILL/power-loss recovery is manual using saved snapshots.
- `extension.report` prepares offline CSVs and optional per-app comparison/trajectory plots. Stable-phase median performance and noise-tolerant default regression determine experimental success separately from user-bound satisfaction. Negative/incomplete data remain visible. Tokens and latency are recorded; no unverified monetary prices are assumed.

### Compatibility and remaining validation

[`src/extension/KERNEL_COMPATIBILITY.md`](src/extension/KERNEL_COMPATIBILITY.md) reviews the eight logical paper controls. EEVDF `base_slice_ns` is not assumed equivalent to removed CFS knobs. `cstate_max` is excluded because a scalar name cannot faithfully represent/recover driver-specific per-CPU idle masks. Busy-poll and paired Intel P-state endpoints plus existing exact-name scheduler interfaces form the candidate set; active controls require operator approval and readable/writable files.

Read-only development-host inspection found kernel `7.3.4-arch1-2`, accessible busy_poll `0`, Intel P-state min/max `9`/`100`, and no accessible named scheduler debugfs/sysctl candidates. This is **not** the future experiment kernel or evidence of write support. No debugfs mount/sudo/write was attempted.

Remaining work is authorized testing/provisioning, not an empirical claim: prepared unit tests are unexecuted; imports, provider schemas, cgroup delegation, readback/rollback, cleanup/interruption, actual TailBench timestamped output, offered-load calibration and all three complete experiments require validation. Existing perf/system-sampler timing limitations remain. The coordinator's additional host tuning surface is intentional: B versus C compares complete architectures, not contextual awareness alone.

## 13. First authorized validation on remote bart

The user subsequently authorized testing and supplied a Gemini key. All execution in this stage used `ssh bart 'COMMAND'`; the local machine was not used for tests, dependencies, workloads, or system changes. Source changes were made in the remote `/work_dir/TuxBot` copy through SSHFS. Detailed scope, failures, fixes and reproduction instructions: [`src/extension/TESTING.md`](src/extension/TESTING.md).

- Remote environment: hostname verified `bart`, Linux `5.15.0-89-lowlatency`, Python 3.10.12. Isolated `/work_dir/tuxbot-venv` contains google-genai/pytest/matplotlib; exact versions and JUnit/log artifacts are under `results/extension-validation/`.
- Final targeted suite: **16 passed**, covering original perf-parser toy tests, extension units, mocked original dual-loop controllers including private contexts/final freeze/missing measurements/storage failures, and mocked full A/B/C runner lifecycles with restoration and CSV/plot export. Compilation/imports passed remotely. No full privileged legacy test suite was run.
- Copied ownership triggered Git dubious-ownership errors in repository-root discovery. The existing `OS_PARAM_TUNING_ROOT=/work_dir/TuxBot` override avoids changing global Git trust. Test fixture mistakes found during initial integration were corrected, rather than silently ignoring persistence/cleanup failures.
- Live Gemini validation found an actual provider-schema incompatibility: `additionalProperties` serializes to rejected `additional_properties` fields. Those provider-schema fields were removed; strict local scope/unknown-key validation remains. Four generation attempts occurred: HTTP 400, HTTP 404 for unavailable-to-new-users Gemini 2.5 Flash-Lite, then two successful independent/coordinated no-op schema checks on Gemini 3.5 Flash-Lite. There was also one authenticated model listing. Successful generations reported **360 billable tokens** total; no monetary balance/charge was verified. No API-generated proposal was applied.
- Extension-only runner/examples now default to Gemini 3.5 Flash/Flash-Lite. Original frozen model metadata is unchanged. Lite was live-validated; the Actor model has not yet been generated against.
- The legacy finish path could log a history-save failure but still report completion; the extension now marks such sessions erroneous and aborts the shared rendezvous. A regression test covers it.
- A real isolated cgroup CPU smoke test initially stopped because ancestor CPU delegation was absent. Root subtree controllers initially contained `memory pids`; CPU was temporarily enabled for the second check and verified restored to exactly the original set afterward. Fresh A/B CPU weights and A quota passed exact readback; parent and child process membership in A was verified; independent-scope escape attempts were rejected; original values restored and all disposable groups removed. Artifacts: `results/cgroup-smoke/`. No real benchmark ran.
- All seven scalar host candidates are readable/reported writable on bart: scheduler debugfs values 3000000/24000000/4000000/500000, busy_poll 0, P-state min/max 45/100. No host tunable was written, so live host actuation/rollback remains unverified. `cstate_max` stays excluded. Machine-wide defaults are not attested by these observations; example `defaults_verified` remains false.
- Credential value was not displayed or committed; the environment file is `/work_dir/.secrets/gemini.env`, outside the repository with mode 0600 and containing directory mode 0700. No SSH private keys/passphrases were accessed.

Still outstanding: provisioning/building real workload dependencies and datasets (submodule directories remain empty), installing/verifying matching perf tooling, real application measurement alignment/load calibration, full multi-window provider-driven tuning, real host-control changes/rollback and live interruption handling. Passing mocks and smoke checks do **not** establish research performance gains or a complete empirical acceptance result.

## 14. First real co-located A/C Sysbench pilot

The user subsequently authorized benchmark provisioning, concurrent Configuration A followed by coordinated C, and plotting. Full progress/failures/commands are preserved in [`progress/002-sysbench-pilot.md`](progress/002-sysbench-pilot.md); current status is indexed by `src/extension/TESTING.md`. The local checkout is the source of truth; all execution/installations/system changes occurred remotely via SSH to hostname-verified bart.

- Sysbench 1.0.20 was installed on bart. Two native workloads replace the unprovisioned TailBench pair for the first real pilot: 4-thread CPU prime computation minimizing the maximum of interval p99 latency, and 4-thread sequential-memory reads over private 256 MiB buffers maximizing MiB/s. Both are TuxBot-supported benchmark families; no database, external data or source build was needed. The user's perf installation produced real counters successfully.
- New `extension.sysbench` bridges continuous one-second native reports to common windows without restarting either app. It selects contained receipt-time-aligned intervals, rejects insufficient/malformed metrics, and preserves percentile aggregation semantics. This is not pooled request p99 or per-request timing. Existing TuxBot collectors still provide OS telemetry.
- `extension.pilot` is a gated supervisor around the unchanged tuning lifecycle: verify six expected initial host values, create a fresh default root, temporarily enable CPU delegation, execute the runner, then independently verify host and ancestor restoration. The normal runner still owns app startup/measurement/actuation and exact selected-value restoration. `host_limits` narrows approved ranges for initial exploration; `require_perf_metrics` requires real IPC. Derived cgroup rates accompany raw endpoints.
- The first A setup attempt failed before workload startup because `Windows` lacked the abstract `cleanup` method; mocked collector tests had not covered construction. Fixed it and added a concrete-class regression test. Failure artifacts were preserved under `results/pilot-01/A-default/`; the successful retry is `A-default-02`. Final targeted test suite: **23 passed**.
- Both successful A and C runs collected 14 simultaneous 8-second windows: three baseline, eight default/tuning, three frozen stable, following 10 seconds of warmup. All windows had app performance, cgroup metrics and shared instructions/cycles/IPC/cache misses, socket CPU load and RAPL power. Configurations remained constant within windows and throughout stable phases. Both exact selected snapshots and initial `memory pids` ancestor delegation were restored; no experimental groups/processes remained.
- C applied **17 validated proposals** (8 Speculator, 9 Actor including final freeze) using Gemini 3.5 Flash-Lite / Flash. Real scheduler/P-state and cgroup CPU controls were exercised with no recorded actuation failures. Successful-decision token totals: 445546 input, 4876 output, 12748 thinking, 463170 reported billable total. Monetary charges/balance were not guessed. Credentials were not displayed and an artifact scan found no key bytes.
- Stable medians: CPU max-interval-p99 3.89 ms in A vs 3.36 ms in C (13.62% lower latency; ratio factor 1.1577, **not the same percentage**); memory throughput 21577.16 vs 21760.09 MiB/s (0.85% higher). C's own baseline factors were 1.1577 / 1.0102. Baseline drift, nonmonotonic tuning windows and one fixed-order pilot pair prevent general/statistical performance claims. B has not been run with real workloads.
- New `plots.py` with `report.py` produces persistent own-baseline/common-A improvement-per-window curves, raw/stable app comparisons, shared telemetry, app resource and measured control trajectories. Raw readbacks at window start avoid attributing later boundary decisions to the wrong earlier measurement. CSVs distinguish raw per-window violations from stable-median bounds. Real PNG/PDF/CSV/JSON/provider/perf artifacts were copied back into ignored local `results/pilot-01/` (about 3.4 MiB), matching the remote copy. Earlier mock figures were temporary and are not those pilot results.

Remaining: independent B with the same workloads, repeated/rerandomized measurement and uncertainty, live interrupted/failed kernel-write recovery, deeper request-level/time-alignment validation and any additional workload adapters. The initial performance observations validate a functioning end-to-end extension, not coordinated superiority or causal isolation of contextual awareness. The newer EEVDF and idle-state exclusions remain unchanged.

## 15. Offline A/C report redesign and protocol provenance

The current plotting task explicitly prohibits experiments, workload/tuning execution and system writes. Only source/config changes, existing measurements, labelled synthetic fixtures and remote offline plotting/data tests were used. Execution logic (`runner.py`, `pilot.py`, controllers/actuators/collectors) was not changed in this stage. Full data contract and commands: `src/extension/EVALUATION.md`; progress: `progress/004-evaluation-redesign.md`.

### Important baseline finding

The newly specified A has **no dedicated workload cgroups**. Historical `A-default-02/results.json` proves that its two apps instead occupied dedicated default-valued child groups (`initial_configuration.application_updates`, child samples and `cgroup_root`). Thus the old pilot is not a valid new-protocol A reference. The existing runner still creates groups in default mode; a separate execution change is needed before collecting a conforming no-cgroup A. A templates are disabled/annotated rather than falsely declaring the existing path compliant.

The report now fails closed on grouped/unknown A topology, contradictory no-cgroup declarations, recorded tuner/actuation evidence, failed A, changed recorded A host controls and incompatible workload/metric/time metadata. Explicit `--allow-legacy-a` permits only visibly qualified historical diagnostics, not relabelling. No conforming measured A exists. Synthetic no-cgroup fixtures are identified as synthetic on every figure. Historical and synthetic outputs are separate under `results/evaluation-redesign/`.

### Evaluation changes

`evaluation.py` centralizes loading/validation/aggregation for the existing `report.py`/`plots.py` entry point. The primary reference is **each metric's median over complete joint A stable windows**. Warmup/initial/tuning A windows are excluded. Every available non-warmup C observation, including unconnected initial C samples, uses that fixed reference. No A/C window-index pairing, own-baseline factors, bounds or rewards enter normalization.

Latency is now ordinary percent reduction `100*(A-C)/A`, throughput percent increase `100*(C-A)/A`, per the new evaluation definition. This does not retroactively change the original paper-analysis ratio formulas in §8. For the historical pilot, the reference is 3.89 ms / 21577.162857 MiB/s from actual A windows 9–11, not the initial A memory baseline. The descriptive old-data summary is 13.624679% / 0.847775%, with explicit topology warnings. Stable aggregates are raw per-run medians before percentages; window-level p99 summaries are not pooled request p99s. Missing measurements stay missing, joint/Pareto points require both metrics from one matching interval, and phases come from raw metadata rather than a window-31 assumption.

Four default figures are relative improvement, stable summary, C applied-control steps and observed Pareto trade-offs. The Pareto plot reuses the exact Figure 1 normalization and synchronized observations; dominance is analysis-only, not a new tuner/optimizer. Independent repetitions require explicit distinct A/C artifacts/conditions; points/ranges are paired-run variability, not window-level confidence intervals. Single-pair summaries are labelled descriptive with no CI.

Control discovery uses actual initial/window-start readbacks, not proposed updates. Modified parameters are grouped by scope/units; unchanged app counterparts may be shown for comparison. Null/missing/mixed/conflicting snapshots are flagged or omitted without invented histories. Unlimited values are labelled categorical states. Host controls appear once, not per app. Optional telemetry is one opt-in diagnostic: host counters stay shared; A requires genuine process-tree records (absent in the pilot); C requires child scope/endpoints and never uses a parent aggregate as an app. Old A cgroup samples are not presented as process data. Bounds have a separate explicit CSV and no unexplained main-plot markers.

Workload settings were not embedded immutably in the old result JSON. `examples/evaluation-pilot.json` therefore records an explicit offline comparison of the real native Sysbench headers. New producers should capture truthful topology and immutable `workload_conditions`. Raw data and legacy fields were not edited; deprecated images are archived while historical CSV/JSON parsing remains possible. Current normalization/provenance metadata and sources are saved alongside the new plots.

### Future configuration and validation status

All five experiment profiles now explicitly request **30 tuning / 20 stable windows**; no such run was executed, and the old raw snapshots remain 8/3. Planned additional combinations are in `examples/workload-pairs.json` with unmeasured relationships. Xapian, Sphinx and CPU-throughput templates reuse existing adapters but require provisioning/load calibration. The Memcached busy-poll/idle hypothesis still requires a proper load generator, actual socket/NIC polling support and a reversible idle-state interface; cstate_max remains excluded. No new benchmark was installed or run.

Plot-only validation ran on bart using `src/extension/test_evaluation.py`; 27 tests cover signed/zero/missing formulas, strict A provenance, raw stable medians, joint timestamps, initial C samples, missing/null histories, dynamic actual controls, optional scope, repetition units and four-figure/CSV generation. Older mocked tuning-loop tests were updated for exporter compatibility but not executed under the current restriction. No provider key was loaded or API call made. The local checkout remains source of truth and mirrors source/results through SSHFS/rsync.

## 16. Live relationship batch supersedes the no-cgroup-A blocker

The user subsequently authorized real execution, requested no further implementation work, and required the successful batch to run in the foreground rather than detached. Results and exact commands/inputs are under `results/relationships-01/`; summary: `results/relationships-01/README.md`, progress: `progress/005-relationship-batch.md`.

Before the execution-only instruction, the default branch was corrected to launch workloads directly in the inherited cgroup without creation, delegation or cgroup-control writes. A rejects a supplied cgroup_root, records/validates inherited launcher membership, and omits child-cgroup telemetry. B/C retain their scoped path. Pilot setup now skips delegation for A; existing lifecycle/restoration remains for C. 48 extension tests passed. No further application-source changes were made after the user asked to just run; the batch recipe is an output artifact, not an added optimizer.

Three provisioned Sysbench regimes qualified in two controlled screening cycles: two four-thread prime workloads respond in the same direction to shared max_perf_pct; CPU latency plus memory bandwidth (8+8 threads) respond oppositely to CPU-group weight redistribution; the 1+1-thread pair pinned to different physical cores has a large CPU response and approximately 0.54% memory response to CPU-only quota restriction. These are control/load-specific, not intrinsic relationships or three independent benchmark suites. No TailBench source is used; an unnecessary failed checkout was removed to recover its space.

All six actual A/C runs completed, each with three baseline, thirty comparison/tuning and twenty frozen stable eight-second windows. Strict reports accept the new no-cgroup A records. Host IPC/cycles/instructions/RAPL are present in all 318 full-run windows; all measured windows have constant control snapshots and each stable phase has one frozen configuration. Host values and parent delegation were restored; no workload/group remained.

No stable aggregate gain was observed: CPU/CPU throughputs −0.098866% / −0.026793%; contended CPU/memory latency reduction −5.589768% and bandwidth −0.316018%; partitioned CPU/memory latency reduction −1.879699% and bandwidth −0.536120%. These are single sequential A→C pairs, not established causal regressions or confidence estimates. The tuner still uses its initial C measurements for internal default bounds, while external normalization uses the actual A steady reference.

The successful foreground batch took 59.50 minutes. The initial detached attempt failed before launching workloads due to a missing result parent directory; its artifacts are preserved. Inference records contain 183 decisions and 10,205,276 reported billable tokens; monetary spend is not independently verified. Complete source/data artifacts and audits were synchronized with rsync. Earlier stage-15 statements that no real no-cgroup A exists are historical and now superseded.

## 17. Silo/Sysbench with paper objectives and a shared initial-mean reference

The user rejected CPU-latency as a substitute for the paper's Sysbench CPU objective, requested averaging the initial three windows, selected Silo p99 minimization versus Sysbench CPU events/s maximization with 30/20 windows, and authorized TailBench installation on bart. Execution remains foreground SSH, local source first and rsync synchronization. Logs and full record: `results/silo-sysbench-01/README.md`, progress `progress/006-silo-sysbench.md`.

Pinned TailBench `2f3098b539a9a3413086fc77e29637937bafd116` was sparsely checked out under `/work_dir/tailbench-src` (harness/Silo only) and built natively; roughly 105 MiB, no external dataset archive needed for in-memory Silo TPC-C. The native harness writes interval CSVs in cwd, ignoring TBENCH_OUTPUT_DIR. A failed smoke attempt exposed this; per-run native working directories with symlinks to the installed binary/dependencies resolved it without patching benchmark source. Other TailBench applications are not installed.

Two small execution issues were corrected before full paired execution. The TailBench bridge handles SIGTERM via its cleanup, and no-cgroup A waits for that cleanup before final process-group kill; this stops Silo's separate native session rather than orphaning it. Opt-in `baseline_aggregation=mean` and a validated `reference_run` let C use exactly the first-three A arithmetic means. `baseline.py` validates identity, completion, workload conditions and host invariance, and C records the source hash/values. Reports retain that shared reference and compute C's stable raw mean before percentages. Historical datasets without the opt-in retain their old median policy. Four added regressions bring the remote extension suite to 52 passing tests. The original dual-loop search/freeze policy was not changed.

An initial 10000-request/s Silo candidate (4 workers, scale 4; Sysbench 8 threads, prime limit 50000) completed A but showed growing queue/latency. The operational stationarity guard rejected it before any C/API call. Its raw A and script/log remain intact. The successful full pair is `run-02`, with Silo at 1000 requests/s, no CPU affinity partitioning, 20 seconds warmup after readiness, and each A/C run collecting 3+30+20 eight-second windows. Captured OS settings were not initialized to TuxBot defaults in A.

Common A reference: 0.3893333333 ms Silo latency summary and 611.4290476190 Sysbench events/s. C stable means: 0.504150 ms and 611.3424285714 events/s, giving -29.490582% latency reduction and -0.014167% throughput improvement. No stable Pareto gain was observed. A's later stable latency mean was itself 0.456350 ms (roughly 17.21% drift from the short reference), so no statistical/causal conclusion follows from this single sequential pair. The selected pair's conflicting classification at 1000 requests/s was not independently established by a controlled knob sweep.

Silo metrics are maxima of interval sojourn-p99 summaries selected using one-second-resolution native CSV timestamps, not pooled request p99 or exact per-request window attribution. Raw C initial metrics remain separate from the shared A targets; controller iteration 0 is a reference seed, not an additional measured C window. Performance constraint violations remain recorded rather than automatically forcing fallback: C violated the shared Silo bound in 15/20 stable windows and the Sysbench bound in 9/20.

All 106 successful full-run windows have positive shared perf/IPC/RAPL, constant within-window controls and a frozen stable configuration. Cleanup/restoration succeeded, original host values and parent `memory pids` delegation were restored, and no native workload/group remained. Four main PNG/PDF figures, optional scoped telemetry, raw/derived CSV/JSON and foreground logs are synced locally. 61 recorded C decisions (30 Speculator, 31 Actor) reported 3,376,467 billable tokens; user confirmed credits had reset, but monetary billing was not independently checked.

## 18. Post-run attribution audit and mock-only correction

A later read-only audit found a real optimizer-context defect: 22/30 Silo/Sysbench tuning-history rows paired metrics with settings committed after measurement. The final Actor blamed 250 us migration cost for window 30, although its actual readback was 1 ms, and described millisecond latency as seconds. Raw window measurements/readbacks remain intact, but the old run is not a clean evaluation of a correctly informed optimizer. Evidence: `results/silo-sysbench-01/run-02/history-attribution-audit.json`; no old measurements or plots were relabelled to hide this.

The user then explicitly requested only a correction and mocked testing: use A stable-phase means as C bounds, fix attribution, shorten windows to five seconds, retain 30/20, and run neither actual workloads nor LLM APIs. Latest record: `progress/007-attribution-fix-mocked.md`, `results/attribution-fix-validation/README.md`.

The shared coordinated/independent `ScopedController` now snapshots its permitted readbacks before/after measurement, rejects mixed windows, and records measured snapshots in `history.parameters` and observation configuration_start/end. It separately saves parameters_after_window for newer commits. Live controls are distinct in prompts; latency/event/ns units are explicit. Scope-private capture preserves independent privacy. This is an extension correction; the original standalone optimizer was not edited.

`load_reference` now defaults to stable_mean: the arithmetic mean over A's complete positive joint stable phase. It verifies no-cgroup untuned completion, identity/conditions, unchanged captured host settings and matching window/warmup durations. C uses those values as default bounds and report reference; latency has an upper bound and throughput a lower bound. C's startup current values remain its actual initial measurements, rather than incorrectly replacing them with A targets. Recorded policy/hash/values prevent report reference substitution; old initial_mean proofs without a policy key remain recognized for historical compatibility.

Future runner defaults and profiles are 5-second windows with 30 tuning/20 stable. `results/silo-sysbench-02/run_experiment.py` is a prepared, syntax/protocol-checked recipe, never executed. Its next C requires a fresh matching five-second A; archived eight-second A data is rejected as a reference. Historical raw inputs/recipes retain their actual settings.

All 57 extension tests passed on bart with outbound socket connections blocked and real provider credentials removed. The integration regression runs the actual scheduler with fake workloads, temporary ordinary control files and mocked SDK/transport, for 30/20 virtual five-second windows. It checks stored metrics, latest/recent prompts and final Actor request against measured configurations. The legacy negative-control replay produces 30/30 misattributed tuning rows; the corrected controller produces 0/30. Each replay has 61 mocked responses, zero API calls, and no actual workload/host execution. Stable-reference tests deliberately distinguish A startup 4/100, A stable 6/120 and C startup 4/100, validating true target selection and real startup context. No performance improvement guarantee/fallback or live post-fix result is claimed.
