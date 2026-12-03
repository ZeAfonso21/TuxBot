# Joint tuning with reported cross-workload trade-offs

One additional joint run was explicitly requested after the solo comparisons.
No workload settings or tuning budget were changed. The new prompt asks for a
brief reported rationale identifying rejected parameter/value changes and the
workload they might harm, when applicable. It does not expose internal reasoning
or establish that the reported explanation is causal.

## Reproduction

On bart, from `/work_dir/TuxBot`:

```bash
export PATH="/work_dir/bin:$PATH"
/work_dir/venv/bin/python scripts/run_eight_knob_experiment.py \
  --workload all --output-root /work_dir/joint_tradeoffs \
  --iterations 10 --post-windows 5 --window-duration 5 --no-gist
```

- CPU: 2 threads, max-prime 20,000; Silo: 2 threads, 1,000 requests/s.
- Eight tunable knobs, percentage ranges 45–100, fixed performance governor.
- Observed-state baseline, outside-of-window updates, five-second windows.
- Ten tuning windows and five frozen windows; optional LLM gist skipped.

Results: `bart:/work_dir/joint_tradeoffs/concurrent_experiment_xv2semc6/`.
The folder contains `tradeoff_rationales.json` (extracted after the run from
optimizer history), all original request/response
logs, `summary.json`, optimizer history, metrics, and the raw-state audit.
Rationales are also in each history entry's `tuner_timing.quick.justification`
and `tuner_timing.reasoning.justification` fields. In outside-of-window mode,
responses recorded in iteration i are applied after that window's measurement.

## Measured result

| Metric | Baseline | Mean of five frozen windows | Relative change |
|---|---:|---:|---:|
| CPU throughput (events/s) | 775.8 | 785.0792 | +1.20% |
| Silo maximum interval p99 (ms) | 0.274 | 0.2534 | -7.52% latency |

Silo's paper-formula gain is +8.13%, distinct from its 7.52% latency reduction.
Mean frozen balanced score: 1.01196. The final configuration uses C6, min_perf_pct
70, max_perf_pct 100, scheduler min/wakeup granularity 4.5 ms, scheduler latency
35 ms, migration cost 1.2 ms, and zero busy polling. Performance remains fixed.

This single run does not show that the new rationale instruction changed tuning
quality: the earlier joint run had +3.10% CPU throughput and -9.12% latency, but
there are no repetitions, confidence intervals, or randomized prompt ablations.

## Examples of actual reported rationales

Actor, iteration 2:

> I rejected POLL for cstate_max to avoid excessive power/thermal constraints that
> might hurt throughput, opting for C1 to balance wake-up latency for silo with
> cpu performance.

Actor, iteration 8:

> We rejected lower granularity values like those in iteration 7 because they
> improved silo latency at the expense of CPU throughput, lowering the overall
> balanced score.

Actor, iteration 10:

> I rejected min_perf_pct=100 because previous iterations with high performance
> floors and low C-states (C1) consistently resulted in lower balanced scores due
> to regressions in CPU throughput, despite potential latency benefits.

These are verbatim excerpts of reported justifications, not independently
verified mechanisms. Some responses report no particular rejected parameter.
Thermal throttling is a model hypothesis here, not a measured explanation.

## How the measurements relate to those claims

| Measured window | C-state cap | Minimum performance % | Min granularity (ms) | CPU events/s | Silo latency (ms) | Balanced score |
|---|---|---:|---:|---:|---:|---:|
| 0, baseline | C6 | 45 | 3 | 775.800 | 0.274 | 1.0000 |
| 3 | C1 | 100 | 8 | 752.400 | 0.252 | 0.9698 |
| 6 | C6 | 45 | 5 | 794.594 | 0.264 | 1.0242 |
| 7 | C6 | 85 | 4 | 787.188 | 0.259 | 1.0147 |

Window 3 combines approximately 3.02% lower CPU throughput with 8.03% lower
latency than the baseline, so a configuration-level trade-off was observed.
Between windows 6 and 7, latency improved while CPU throughput and the combined
score fell. However, the rows change multiple knobs, omit other changed settings,
and use only short individual measurements. They cannot isolate the effect of
C1, frequency floor, or scheduler granularity separately.

The minimum-ratio objective also matters: CPU was usually the weakest normalized
target, so additional Silo improvement alone often could not improve the combined
score. Choosing a less latency-focused configuration does not necessarily mean
the alternative would have harmed CPU; it can also reflect this objective.

A controlled replay of candidate configurations under both workload mixes would
be needed to test a specific counterfactual. No such extra replay or model calls
were made in this run.

Verification: 20 applied responses (10 per agent), 23 successful readback batches,
16 complete metric windows, all 71 original controls independently verified
restored, and no workload processes left running.
