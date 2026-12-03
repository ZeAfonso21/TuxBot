# CPU-only and Silo-only comparisons

The runners are now part of the repository:

- `scripts/run_eight_knob_experiment.py`: the eight-knob protocol, raw-state
  snapshot/restoration, readback auditing, and fixed performance governor.
- `scripts/run_concurrent_experiment.py`: shared CLI, execution, metric summary,
  and governor restoration. Its standalone entry point is governor-only; use the
  eight-knob runner for the full OS experiment.

The original remote runners used for the earlier experiments remain in their
result folders' `provenance/` snapshots. The repository copies have been adapted
into import-safe CLI scripts rather than depending on `/work_dir/TuxBot` or
running at import time. A working directory, output root, and key location can
be selected without editing the scripts. Neither file contains an API key.

## Controlled comparison

Keep these settings unchanged across joint and solo runs:

- Eight tunable knobs, with both percentage limits adapted to 45–100 on bart.
- Governor fixed to `performance`, including the observed-state baseline.
- Sysbench: 2 threads, max-prime 20,000, continuous execution.
- Silo: 2 threads, 1,000 requests/s, the same database scale and warm-up settings.
- Five-second baseline, 10 tuning windows, 5 frozen windows.
- Outside-of-window mode, the same models, and at most one runner-level attempt
  per model request. This is not a repeated statistical evaluation.

The eight-knob runner gives startup at least 20 seconds, matching the existing
Silo startup procedure. This also prevents CPU-only baseline collection from
starting immediately after process launch while joint CPU work would otherwise
have already run throughout Silo startup.

Only workload selection changes. The runs must execute **sequentially**, because
the controls are host-wide. Each run establishes a new local baseline and restores
all captured controls before the next run. Do not start another tuner on the host
at the same time.

`BenchmarkManager` already supports one child. Workload names, targets, count,
and additional metric keys come from `config.workloads`; they are not hardcoded
in the prompt. With one workload, balanced_score is simply its normalized target.
The prompt says SINGLE WORKLOAD and does not ask the model to protect an absent
second workload.

## Reproduce on bart

Commands run on bart, from the synchronized project root:

```bash
cd /work_dir/TuxBot
export PATH="/work_dir/bin:$PATH"

/work_dir/venv/bin/python scripts/run_eight_knob_experiment.py \
  --workload silo --output-root /work_dir/individual_silo \
  --iterations 10 --post-windows 5 --window-duration 5 --no-gist

# Run only after the first command finishes and restoration succeeds.
/work_dir/venv/bin/python scripts/run_eight_knob_experiment.py \
  --workload cpu --output-root /work_dir/individual_cpu \
  --iterations 10 --post-windows 5 --window-duration 5 --no-gist
```

The key is read from GEMINI_API_KEY when set, otherwise from
`/work_dir/GEMINI_API_KEY`; use `--key-file /protected/path` to change the fallback.
Use `--config` to select another compatible BenchmarkManager configuration.
`--workload all` retains both workloads. The default budget is already 10/5 from
`config/concurrent_cpu_silo_8knobs.json`. `--no-gist` skips the optional extra LLM
summary request, not any tuning windows. The initial solo comparison reused the
completed joint run at `bart:/work_dir/concurrent_experiment_vlzl0oi1/`.
A subsequently requested joint run with trade-off rationales is documented in
[Joint trade-off run](JOINT_TRADEOFF_RUN.md).

Each fresh result folder contains `effective_config.json`, `summary.json`,
`original_controls.json`, `baseline_parameters.json`, `parameter_readback.jsonl`,
`eight_knob_protocol.json`, application/system metrics, LLM request/response logs,
optimizer history, and copies of both runner scripts under `provenance/`.
The summary uses a workload-keyed map, so single-workload results never depend on
metrics from a missing application.

## Comparing relative gains with the paper

The screenshot reports Sys-CPU stable improvement of about -0.5%, and Silo of
1721.3%. The repository's table generator defines improvement as:

```text
Throughput gain (%) = 100 * (tuned / default - 1)
Latency gain (%)    = 100 * (default / tuned - 1)
Latency reduction  = 100 * (1 - tuned / default)
```

Thus Silo's 1721.3% is roughly an 18.2x latency speedup, or a 94.5% latency
reduction, not a reduction greater than 100%. The new runner reports
`paper_style_gain_pct` for each workload and also `latency_reduction_pct` for Silo.
The original joint result's 9.12% latency reduction corresponds to about 10.03%
using the paper's ratio formula.

Relative numbers remain sensitive to utilization, queueing, thread count,
initial settings, and measurement procedure, not just machine speed. The paper's
quoted hosts have two Xeon Silver 4114 processors (40 hardware threads), 192 GiB
RAM, Ubuntu 22.04.2, and Linux 5.15.0-160-generic. The retained paper configs use
40 threads and QPS 2,700 for Silo, and 40 threads/max-prime 50,000 for Sysbench;
we intentionally **do not** switch to those settings for this concurrency test.
They also use 30 tuning/20 frozen windows and in-window tuning. Our small-budget
outside-of-window runs are an ablation of workload coexistence, not a replication
of the paper's complete evaluation. In particular, our denominator is one
pre-tuning window, not a separate multi-window fixed-control experiment.
Silo still uses the adapter's maximum interval p99, not whole-window p99.

## Completed small-budget results

Each solo run completed once on bart with the settings above. The existing joint
run was reused; no new joint run or repeat was charged to the API budget.

| Benchmark | Earlier joint gain | Solo gain | Paper stable gain (screenshot) |
|---|---:|---:|---:|
| Sys-CPU throughput | +3.10% | +1.36% | -0.5% |
| Silo latency, paper ratio formula | +10.03% | +43.51% | +1721.3% |

Silo latency reduction is 30.32% alone versus 9.12% in the joint run. In this trial
Silo alone improved more, but did not approach the paper's relative result. Its
baseline also differed: 0.312 ms alone versus 0.272 ms jointly; frozen means were
0.2174 and 0.2472 ms respectively. The relative difference therefore includes
baseline/headroom effects, not just differences in the chosen OS settings.

Selected settings illustrate different choices:

| Setting | Joint | Silo only | CPU only |
|---|---|---|---|
| cstate_max | C3 | C1 | C6 |
| min_perf_pct | 90 | 100 | 100 |
| max_perf_pct | 100 | 100 | 100 |
| min_granularity_ns | 5,000,000 | 1,050,000 | 500,000 |
| latency_ns | 40,000,000 | 10,500,000 | 4,000,000 |

This is consistent with a latency-focused solo choice, but it does not establish
that the joint LLM deliberately rejected a better Silo setting to protect CPU.
There was no counterfactual replay or repeated-trial significance test. Those
would be needed before making a causal claim. The initial comparison stopped
after the two solo runs; the later joint-rationale run did not add controlled
counterfactual replays either.

Results on bart:

- Silo: `/work_dir/individual_silo/concurrent_experiment_kod4ngzt/`
- CPU: `/work_dir/individual_cpu/concurrent_experiment_z8w8wve7/`
- Combined comparison: `/work_dir/individual_comparison.json`

Verification: 64 targeted tests passed remotely. Each solo result has 16 complete
application/system windows, 20 model-response logs (10 per agent, no gist call),
23 successful write/readback batches, and 71 verified restored controls. No
workload processes remained after the pair.

## Optional trade-off reasoning

For multiple workloads only, the prompt and the existing `justification` field
now request this conditional explanation:

> When applicable, identify a parameter/value considered but rejected because it
> could benefit one running workload while harming another. Name the affected
> workloads and distinguish measured evidence from a prediction. Do not invent a
> trade-off when none is evident.

No new mandatory response field or extra API request is introduced. This is an
LLM explanation, not evidence that the claimed counterfactual is correct. A
larger solo gain would be consistent with workload interaction, but one stochastic
run cannot prove the LLM deliberately sacrificed Silo to protect CPU throughput.
Verifying a specific compromise would require applying and measuring the rejected
or solo-selected configuration under both workload mixes.
