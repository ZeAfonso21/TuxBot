"""Configuration and prompt descriptions for concurrent CPU/Silo tuning."""

import re


TARGETS = {
    "sysbench_cpu": ("throughput", "maximize", "events/second"),
    "silo": ("latency_p99", "minimize", "ms; maximum interval end-to-end p99"),
}


def validate_workloads(config):
    """Reject unsupported workloads and options before launching any processes."""
    if not isinstance(config.workloads, list) or not config.workloads:
        raise ValueError('benchmark="multi" requires a nonempty workloads list')
    names = set()
    silo_count = 0
    for spec in config.workloads:
        if not isinstance(spec, dict) or set(spec) - {"name", "benchmark", "options"}:
            raise ValueError("Each workload accepts name, benchmark, and options only")
        name = spec.get("name", "")
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", name):
            raise ValueError("Workload names must start with a letter and contain letters, digits, _ or -")
        if name in names:
            raise ValueError(f"Duplicate workload name: {name}")
        names.add(name)
        kind = spec.get("benchmark")
        if not isinstance(kind, str) or kind not in TARGETS:
            raise ValueError(f"Unsupported concurrent benchmark: {kind}; use sysbench_cpu or silo")
        options = spec.get("options", {})
        if not isinstance(options, dict):
            raise ValueError(f"{name}: options must be an object")
        allowed = {"pin_to_cores"}
        if kind == "sysbench_cpu":
            allowed.update({"sysbench_threads", "sysbench_cpu_max_prime", "sysbench_rate"})
        else:
            silo_count += 1
            allowed.update({
                "tailbench_root", "tailbench_data_root", "tailbench_qps", "tailbench_threads",
                "tailbench_warmupreqs", "tailbench_maxreqs", "tailbench_minsleepns",
                "tailbench_metrics_interval_sec", "tailbench_silo_scale_factor",
            })
            interval = options.get("tailbench_metrics_interval_sec", config.tailbench_metrics_interval_sec)
            if not isinstance(interval, (int, float)) or not 0 < interval < config.window_duration:
                raise ValueError("Silo reporting interval must be positive and shorter than the window")
        if set(options) - allowed:
            raise ValueError(f"{name}: unsupported options: {sorted(set(options) - allowed)}")
        for key in allowed - {"pin_to_cores", "tailbench_root", "tailbench_data_root"}:
            value = options.get(key, getattr(config, key))
            if value is None:
                continue
            minimum = 0 if key in {"tailbench_warmupreqs", "tailbench_minsleepns"} else 1
            if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
                raise ValueError(f"{name}: {key} must be an integer >= {minimum}")
    # TailBench uses shared files in the Silo work directory as well as output_dir.
    if silo_count > 1:
        raise ValueError("Concurrent mode currently supports at most one Silo instance")
    if config.window_duration <= 1:
        raise ValueError("Concurrent mode needs window_duration > 1 for interval reporting")


def configure_multi_application(config):
    """Select the combined objective and expose each application's target to both agents."""
    validate_workloads(config)
    config.optimization_metric = "balanced_score"
    config.optimization_goal = "maximize"
    config.llm_measure_default_before_tuning = True
    fields = []
    for spec in config.workloads:
        metric, _, _ = TARGETS[spec["benchmark"]]
        fields.extend([f'{spec["name"]}.{metric}', f'{spec["name"]}.normalized'])
    for attribute in (
        "llm_additional_metrics", "llm_actor_additional_metrics", "llm_speculator_additional_metrics",
    ):
        existing = getattr(config, attribute, None)
        if existing is not None or attribute == "llm_additional_metrics":
            setattr(config, attribute, list(dict.fromkeys([*(existing or []), *fields])))


def multi_application_task(config):
    """Describe the shared-host targets and the exact non-compensating score."""
    count = len(config.workloads)
    if count > 1:
        lines = [
            f"CONCURRENT WORKLOADS: Tune one shared OS configuration for {count} workloads.",
            "All workloads run concurrently; a knob change may help one and hurt another.",
        ]
    else:
        lines = [
            "SINGLE WORKLOAD: Tune OS parameters for 1 workload.",
            "Optimize this workload alone; do not constrain it for absent workloads.",
        ]
    for spec in config.workloads:
        metric, direction, unit = TARGETS[spec["benchmark"]]
        lines.append(f'- {spec["name"]} ({spec["benchmark"]}): {direction.upper()} '
                     f'{spec["name"]}.{metric} [{unit}].')
    lines.extend([
        "Each target has a fixed baseline from window 0, measured with all workloads running before tuning.",
        "For throughput, normalized = current / baseline. For latency, normalized = baseline / current.",
    ])
    if count > 1:
        lines.extend([
            "MAXIMIZE balanced_score = MINIMUM of all workload normalized values (baseline score = 1).",
            "A score > 1 means every target improved; gains in one workload cannot compensate for a regression in another.",
            "Compare each raw target and normalized value in the history; prioritize the weakest normalized target.",
        ])
        if not getattr(config, 'llm_minimal_prompt_mode', False):
            lines.append(
                "In justification, when applicable, identify a parameter/value considered but rejected because it "
                "could benefit one running workload while harming another. Name the affected workloads and "
                "distinguish measured evidence from a prediction. Do not invent a trade-off when none is evident."
            )
    else:
        lines.append("MAXIMIZE balanced_score = this workload's normalized value (baseline score = 1).")
    if {'min_perf_pct', 'max_perf_pct'} <= config.parameter_ranges.keys():
        lines.append("Parameter constraint: min_perf_pct must be <= max_perf_pct.")
    return "\n".join(lines)
