"""Concurrent orchestration tests require neither root nor installed benchmarks."""

from copy import deepcopy
import io
import json
from pathlib import Path
import threading
import time

import pytest

from optimizer.benchmark import BenchmarkInterface, BenchmarkMetrics
from optimizer.benchmarks.benchmark_manager import BenchmarkManager
from optimizer.benchmarks.multi_application import configure_multi_application, multi_application_task, validate_workloads
from optimizer.benchmarks.sysbench_cpu_continuous import SysbenchCPUContinuousBenchmark
from optimizer.config import SimpleConfig


@pytest.fixture
def config(tmp_path, monkeypatch):
    monkeypatch.setenv("OS_PARAM_TUNING_ROOT", str(tmp_path))
    return SimpleConfig(benchmark="multi", results_dir=str(tmp_path), window_duration=5, workloads=[
        {"name": "cpu", "benchmark": "sysbench_cpu", "options": {"sysbench_threads": 2}},
        {"name": "db", "benchmark": "silo", "options": {"tailbench_qps": 100}},
    ])


class FakeBenchmark(BenchmarkInterface):
    """Use barriers to prove that lifecycle and window operations are concurrent."""

    barrier = None
    failed_start = None
    failed_window = None
    failed_cleanup = None

    def __init__(self, config):
        super().__init__(config)
        self.cleaned = False
        self.started = False

    def pre_execute(self):
        self.barrier.wait(timeout=3)
        self.started = True
        return self.config.benchmark != self.failed_start

    def execute_window(self, window_number, duration):
        self.barrier.wait(timeout=3)
        if self.config.benchmark == self.failed_window:
            raise RuntimeError("measurement failure")
        # All these methods must be harmless in a managed child.
        self.start_system_measurement(window_number, duration)
        info = self.collect_perf_metrics(window_number, duration)
        assert info == {}
        self.finalize_perf_metrics(window_number, info)
        result = BenchmarkMetrics(throughput=100, extra_metrics={
            "latency_p99": 10, "intervals_aggregated": 3,
        })
        self._populate_system_metrics(result, window_number, 0, 0)
        assert "system_metrics" not in result.extra_metrics
        return result

    def parse_results(self, output_dir):
        raise NotImplementedError

    def cleanup(self):
        self.barrier.wait(timeout=3)
        self.cleaned = True
        if self.config.benchmark == self.failed_cleanup:
            raise RuntimeError("cleanup failure")


@pytest.fixture
def manager(config, monkeypatch):
    from optimizer.benchmarks import sysbench_cpu_continuous, tailbench
    FakeBenchmark.barrier = threading.Barrier(2)
    FakeBenchmark.failed_start = None
    FakeBenchmark.failed_window = None
    FakeBenchmark.failed_cleanup = None
    monkeypatch.setattr(sysbench_cpu_continuous, "SysbenchCPUContinuousBenchmark", FakeBenchmark)
    monkeypatch.setattr(tailbench, "TailbenchBenchmark", FakeBenchmark)
    return BenchmarkManager(config)


def measurements(cpu=100, latency=10):
    return {
        "cpu": BenchmarkMetrics(throughput=cpu, extra_metrics={"intervals_aggregated": 3}),
        "db": BenchmarkMetrics(extra_metrics={"latency_p99": latency, "intervals_aggregated": 3}),
    }


def test_eight_knob_config_only_adapts_percentage_ranges_to_bart():
    root = Path(__file__).resolve().parents[1]
    config = json.loads((root / 'config/concurrent_cpu_silo_8knobs.json').read_text())
    for workload in ('sysbench_cpu_tput', 'silo_hi_p99'):
        original = json.loads((root / f'reproduction/configs/common/{workload}/sematune_app.json').read_text())
        expected = dict(original['parameter_ranges'])
        expected.update(min_perf_pct=[45, 100], max_perf_pct=[45, 100])
        assert config['parameter_ranges'] == expected
        assert set(config['parameters_to_tune']) == set(original['parameters_to_tune'])
    assert len(config['parameters_to_tune']) == 8
    assert config['fixed_parameters'] == {'scaling_governor': 'performance'}
    assert 'scaling_governor' not in config['parameter_ranges']


def test_configuration_targets_and_round_trip(config):
    configure_multi_application(config)
    configure_multi_application(config)
    assert config.optimization_metric == "balanced_score"
    assert config.optimization_goal == "maximize"
    assert config.llm_measure_default_before_tuning
    assert config.llm_additional_metrics == ["cpu.throughput", "cpu.normalized", "db.latency_p99", "db.normalized"]
    assert SimpleConfig.from_dict(config.to_dict()).workloads == config.workloads
    task = multi_application_task(config)
    assert "2 workloads" in task
    assert "cpu.throughput [events/second]" in task
    assert "db.latency_p99 [ms" in task
    assert "MINIMUM" in task


@pytest.mark.parametrize("workloads", [
    [],
    [{"name": "../cpu", "benchmark": "sysbench_cpu"}],
    [{"name": "cpu", "benchmark": "unknown"}],
    [{"name": "cpu", "benchmark": "sysbench_cpu", "options": {"results_dir": "bad"}}],
    [{"name": "db", "benchmark": "silo"}, {"name": "db", "benchmark": "silo"}],
    [{"name": "db1", "benchmark": "silo"}, {"name": "db2", "benchmark": "silo"}],
    [{"name": "db", "benchmark": "silo", "options": {"tailbench_metrics_interval_sec": 5}}],
])
def test_invalid_workloads_rejected(config, workloads):
    config.workloads = workloads
    with pytest.raises(ValueError):
        validate_workloads(config)


def test_children_have_isolated_paths_and_no_system_collection(manager, config):
    assert not any(child.collect_system_metrics for child in manager.benchmarks.values())
    assert manager.benchmarks["cpu"].config.results_dir != manager.benchmarks["db"].config.results_dir
    assert manager.benchmarks["cpu"].config.sysbench_threads == 2
    assert manager.benchmarks["db"].config.tailbench_app == "silo"
    assert config.sysbench_threads == 16


@pytest.mark.parametrize('kind', ['sysbench_cpu', 'silo'])
def test_manager_accepts_one_workload_without_a_second_target(config, monkeypatch, kind):
    from optimizer.benchmarks import sysbench_cpu_continuous, tailbench
    config.workloads = [spec for spec in config.workloads if spec['benchmark'] == kind]
    FakeBenchmark.barrier = threading.Barrier(1)
    FakeBenchmark.failed_start = None
    FakeBenchmark.failed_cleanup = None
    monkeypatch.setattr(sysbench_cpu_continuous, 'SysbenchCPUContinuousBenchmark', FakeBenchmark)
    monkeypatch.setattr(tailbench, 'TailbenchBenchmark', FakeBenchmark)
    manager = BenchmarkManager(config)
    try:
        assert manager.pre_execute()
        assert len(manager.benchmarks) == 1
        name = config.workloads[0]['name']
        metrics = measurements()[name]
        baseline = manager._combine_metrics({name: metrics}, 0, 5)
        assert baseline.get_metric('balanced_score') == 1
        if kind == 'sysbench_cpu':
            metrics.throughput *= 1.2
        else:
            metrics.extra_metrics['latency_p99'] /= 1.2
        updated = manager._combine_metrics({name: metrics}, 5, 10)
        assert updated.get_metric('balanced_score') == pytest.approx(1.2)
    finally:
        manager.cleanup()


def test_score_normalization_and_noncompensation(manager):
    baseline = manager._combine_metrics(measurements(), 0, 5)
    assert baseline.get_metric("balanced_score") == 1
    worse_cpu = manager._combine_metrics(measurements(cpu=80, latency=2), 5, 10)
    assert worse_cpu.get_metric("cpu.normalized") == 0.8
    assert worse_cpu.get_metric("db.normalized") == 5
    assert worse_cpu.get_metric("balanced_score") == 0.8
    improved = manager._combine_metrics(measurements(cpu=120, latency=5), 10, 15)
    assert improved.get_metric("balanced_score") == 1.2
    assert manager.baselines == {"cpu": 100, "db": 10}
    zero = manager._combine_metrics(measurements(cpu=0), 15, 20)
    assert zero.get_metric("balanced_score") == 0


@pytest.mark.parametrize("cpu,latency", [(float("nan"), 10), (100, 0), (100, float("inf")), (-1, 10)])
def test_invalid_metrics_do_not_establish_a_baseline(manager, cpu, latency):
    with pytest.raises(RuntimeError):
        manager._combine_metrics(measurements(cpu, latency), 0, 5)
    assert manager.baselines == {}


def test_one_host_collection_shared_window_and_persistence(manager, monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(manager, "start_system_measurement", lambda *args: calls.append("system"))
    monkeypatch.setattr(manager, "collect_perf_metrics", lambda *args: calls.append("perf") or {})
    monkeypatch.setattr(manager, "finalize_perf_metrics", lambda *args: None)
    monkeypatch.setattr(manager, "_populate_system_metrics", lambda result, *args: result.extra_metrics.update(
        {"system_metrics": {"cpu_load_cores_pct": 90}}))
    assert manager.pre_execute()
    result = manager.execute_window(0, 0)
    assert calls == ["system", "perf"]
    assert result.get_metric("balanced_score") == 1
    assert manager.benchmarks["cpu"].measurement_window == manager.benchmarks["db"].measurement_window
    for name in ("cpu", "db"):
        record = json.loads((tmp_path / name / "metrics.jsonl").read_text())
        assert record["window"] == 0
        assert record["normalized"] == 1
    assert json.loads((tmp_path / "system_metrics.jsonl").read_text())["metrics"]["cpu_load_cores_pct"] == 90
    assert (tmp_path / "window_0_combined.json").exists()
    manager.cleanup()
    assert all(child.cleaned for child in manager.benchmarks.values())


def test_start_failure_cleans_all_children(manager):
    FakeBenchmark.failed_start = "tailbench"
    with pytest.raises(RuntimeError, match="Failed to start workload db"):
        manager.pre_execute()
    assert all(child.cleaned for child in manager.benchmarks.values())


def test_cleanup_failure_still_waits_for_other_children(manager):
    FakeBenchmark.failed_cleanup = "sysbench_cpu"
    with pytest.raises(RuntimeError, match="cpu: cleanup failure"):
        manager.cleanup()
    assert all(child.cleaned for child in manager.benchmarks.values())


def test_window_failure_not_scored(manager, monkeypatch):
    FakeBenchmark.failed_window = "tailbench"
    monkeypatch.setattr(manager, "start_system_measurement", lambda *args: None)
    monkeypatch.setattr(manager, "collect_perf_metrics", lambda *args: {})
    monkeypatch.setattr(manager, "finalize_perf_metrics", lambda *args: None)
    with pytest.raises(RuntimeError, match="Workload db failed"):
        manager.execute_window(1, 0)
    assert manager.baselines == {}


def test_continuous_cpu_uses_one_process_and_never_reuses_reports(config, monkeypatch):
    child_config = deepcopy(config)
    child_config.benchmark = "sysbench_cpu"
    benchmark = SysbenchCPUContinuousBenchmark(child_config)
    benchmark.collect_system_metrics = False
    commands = []

    class Process:
        def __init__(self):
            self.stdout = io.StringIO("header\n[ 1s ] thds: 2 eps: 100.0 lat(ms,99%): 1\n"
                                     "[ 2s ] thds: 2 eps: 200.0 lat(ms,99%): 1\n"
                                     "[ 3s ] thds: 2 eps: 300.0 lat(ms,99%): 1\n")
        def poll(self):
            return None
        def terminate(self):
            pass
        def wait(self, timeout=None):
            return 0

    def popen(cmd, **kwargs):
        commands.append(cmd)
        return Process()

    monkeypatch.setattr("optimizer.benchmarks.sysbench_cpu_continuous.subprocess.Popen", popen)
    benchmark.pre_execute()
    benchmark._reader.join(timeout=3)
    start = benchmark._process_start
    benchmark.measurement_window = (start, start + 2, time.monotonic())
    assert benchmark.execute_window(0, 2).throughput == 150
    benchmark.measurement_window = (start + 2, start + 3, time.monotonic())
    assert benchmark.execute_window(1, 1).throughput == 300
    with pytest.raises(RuntimeError, match="No fresh"):
        benchmark.execute_window(2, 1)
    assert len(commands) == 1
    assert "--time=0" in commands[0] and "--report-interval=1" in commands[0]
    benchmark.cleanup()


def test_managed_silo_runs_in_metrics_directory(config, monkeypatch, tmp_path):
    from optimizer.benchmarks.tailbench import TailbenchBenchmark
    config.benchmark = "tailbench"
    config.tailbench_app = "silo"
    config.tailbench_output_dir = str(tmp_path / "isolated-silo")
    config.tailbench_warmupreqs = 0
    benchmark = TailbenchBenchmark(config)
    benchmark.managed_by_benchmark_manager = True
    captured = {}

    def popen(command, **kwargs):
        captured.update(command=command, **kwargs)
        return type("Process", (), {"pid": 1234, "poll": lambda self: None})()

    monkeypatch.setattr("optimizer.benchmarks.tailbench.subprocess.Popen", popen)
    monkeypatch.setattr("optimizer.benchmarks.tailbench.time.sleep", lambda seconds: None)
    try:
        assert benchmark.pre_execute()
        assert captured["cwd"] == benchmark.metrics_dir
        assert str(Path(benchmark.workdir) / benchmark.app_config.binary_name) in captured["command"]
        assert captured["start_new_session"] is True
    finally:
        benchmark.log_file.close()


def test_silo_shared_windows_do_not_include_future_or_boundary_samples(config, monkeypatch, tmp_path):
    import datetime
    from optimizer.benchmarks.tailbench import TailbenchBenchmark
    config.benchmark = "tailbench"
    config.tailbench_app = "silo"
    config.tailbench_output_dir = str(tmp_path / "intervals")
    benchmark = TailbenchBenchmark(config)
    benchmark.measurement_window = (100, 105, time.monotonic())
    for number in (100, 101, 105, 106):
        (Path(benchmark.metrics_dir) / f"lats_interval_{number}.csv").touch()
    monkeypatch.setattr(benchmark, "_read_interval_metrics_file", lambda path: {
        "parsed_timestamp": datetime.datetime.fromtimestamp(int(Path(path).stem.split("_")[-1])),
        "count": 100,
    })
    result = benchmark._collect_metrics_in_window(datetime.datetime.fromtimestamp(100),
                                                  datetime.datetime.fromtimestamp(105))
    assert len(result) == 2
