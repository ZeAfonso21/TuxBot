"""One benchmark interface coordinating concurrent applications and shared host metrics."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import asdict
import json
import math
from pathlib import Path
import time

from ..benchmark import BenchmarkInterface, BenchmarkMetrics
from .multi_application import TARGETS, configure_multi_application


class BenchmarkManager(BenchmarkInterface):
    """Keep the dual loop unchanged while measuring multiple persistent workloads."""

    def __init__(self, config):
        """Build isolated child configurations and select a baseline-normalized objective."""
        configure_multi_application(config)
        super().__init__(config)
        self.benchmarks = {}
        self.baselines = {}
        for spec in config.workloads:
            child_config = deepcopy(config)
            child_config.workloads = []
            child_config.benchmark = "sysbench_cpu" if spec["benchmark"] == "sysbench_cpu" else "tailbench"
            child_config.results_dir = str(Path(self.results_dir) / spec["name"])
            for key, value in spec.get("options", {}).items():
                setattr(child_config, key, value)
            metric, goal, _ = TARGETS[spec["benchmark"]]
            child_config.optimization_metric = metric
            child_config.optimization_goal = goal
            if spec["benchmark"] == "sysbench_cpu":
                from .sysbench_cpu_continuous import SysbenchCPUContinuousBenchmark
                child = SysbenchCPUContinuousBenchmark(child_config)
            else:
                from .tailbench import TailbenchBenchmark
                child_config.tailbench_app = "silo"
                child_config.tailbench_output_dir = str(Path(child_config.results_dir) / "intervals")
                child = TailbenchBenchmark(child_config)
            child.collect_system_metrics = False
            child.managed_by_benchmark_manager = True
            self.benchmarks[spec["name"]] = child

    def pre_execute(self):
        """Launch all workloads concurrently; clean up every child if any startup fails."""
        try:
            with ThreadPoolExecutor(max_workers=len(self.benchmarks)) as pool:
                futures = {name: pool.submit(child.pre_execute) for name, child in self.benchmarks.items()}
                for name, future in futures.items():
                    if not future.result():
                        raise RuntimeError(f"Failed to start workload {name}")
        except BaseException:
            self.cleanup()
            raise
        return True

    def update_workload(self, iteration):
        """Forward legacy workload updates without adding a second tuning loop."""
        for child in self.benchmarks.values():
            child.update_workload(iteration)

    def execute_window(self, window_number, duration):
        """Measure children concurrently over one shared interval and collect host metrics once."""
        start = time.time()
        end = start + duration
        deadline = time.monotonic() + duration
        results = {}
        perf_info = {}
        with ThreadPoolExecutor(max_workers=len(self.benchmarks)) as pool:
            futures = {}
            for name, child in self.benchmarks.items():
                child.measurement_window = (start, end, deadline)
                futures[name] = pool.submit(child.execute_window, window_number, duration)
            try:
                self.start_system_measurement(window_number, duration)
                perf_info = self.collect_perf_metrics(window_number, duration)
                time.sleep(max(0, deadline - time.monotonic()))
            finally:
                try:
                    if perf_info:
                        self.finalize_perf_metrics(window_number, perf_info)
                finally:
                    # The collector writes its JSON at completion; join before parsing it.
                    if self._system_measurement_thread is not None:
                        self._system_measurement_thread.join()
            for name, future in futures.items():
                try:
                    results[name] = future.result()
                except Exception as exc:
                    raise RuntimeError(f"Workload {name} failed in window {window_number}") from exc
        combined = self._combine_metrics(results, start, end)
        self._populate_system_metrics(combined, window_number, start, end)
        self._save_window(window_number, results, combined)
        return combined

    def _combine_metrics(self, results, start, end):
        """Use worst normalized performance so one application's gain cannot hide another's loss."""
        values = {}
        for spec in self.config.workloads:
            name = spec["name"]
            metric, direction, _ = TARGETS[spec["benchmark"]]
            result = results[name]
            value = result.get_metric(metric)
            if not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
                raise RuntimeError(f"{name}: invalid target measurement {value!r}")
            if result.extra_metrics.get("intervals_aggregated", 0) <= 0:
                raise RuntimeError(f"{name}: no fresh interval measurements")
            if direction == "minimize" and value == 0:
                raise RuntimeError(f"{name}: latency must be positive")
            values[name] = value
        if not self.baselines:
            if any(value <= 0 for value in values.values()):
                raise RuntimeError("All baseline target measurements must be positive")
            self.baselines = values.copy()
        extra = {"window_start_time": start, "window_end_time": end}
        ratios = []
        for spec in self.config.workloads:
            name = spec["name"]
            metric, direction, _ = TARGETS[spec["benchmark"]]
            value, baseline = values[name], self.baselines[name]
            ratio = value / baseline if direction == "maximize" else baseline / value
            if not math.isfinite(ratio):
                raise RuntimeError(f"{name}: normalized measurement is not finite")
            extra[f"{name}.{metric}"] = value
            extra[f"{name}.baseline"] = baseline
            extra[f"{name}.normalized"] = ratio
            ratios.append(ratio)
        extra["balanced_score"] = min(ratios)
        return BenchmarkMetrics(extra_metrics=extra)

    def _save_window(self, window_number, results, combined):
        """Append one plotting record per application and one for the shared host."""
        common = {
            "window": window_number,
            "window_start_time": combined.extra_metrics["window_start_time"],
            "window_end_time": combined.extra_metrics["window_end_time"],
        }
        for name, metrics in results.items():
            record = {**common, "metrics": asdict(metrics), "baseline": self.baselines[name],
                      "normalized": combined.extra_metrics[f"{name}.normalized"]}
            with (Path(self.results_dir) / name / "metrics.jsonl").open("a") as output:
                output.write(json.dumps(record, allow_nan=False) + "\n")
        with (Path(self.results_dir) / "system_metrics.jsonl").open("a") as output:
            output.write(json.dumps({**common, "metrics": combined.extra_metrics.get("system_metrics", {})},
                                    allow_nan=False) + "\n")
        (Path(self.results_dir) / f"window_{window_number}_combined.json").write_text(
            json.dumps(asdict(combined), indent=2, allow_nan=False)
        )

    def parse_results(self, output_dir):
        """Combined results are produced directly by execute_window, not reparsed from logs."""
        raise NotImplementedError("Use execute_window() for combined metrics")

    def cleanup(self):
        """Stop all owned workloads concurrently, waiting for every cleanup even on failure."""
        errors = []
        with ThreadPoolExecutor(max_workers=len(self.benchmarks)) as pool:
            futures = {name: pool.submit(child.cleanup) for name, child in self.benchmarks.items()}
            for name, future in futures.items():
                try:
                    future.result()
                except Exception as exc:
                    errors.append(f"{name}: {exc}")
        if errors:
            raise RuntimeError("Workload cleanup failed: " + "; ".join(errors))
