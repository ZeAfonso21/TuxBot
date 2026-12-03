"""Check that post-window knob updates cannot relabel measured configurations."""

from types import SimpleNamespace

import pytest

from optimizer.benchmark import BenchmarkMetrics
from optimizer.config import SimpleConfig
from optimizer import dual_loop_optimizer as module


@pytest.mark.parametrize("mode,expected", [("outside-of-window", 1), ("in-window", 2)])
def test_history_and_best_use_measured_configuration(monkeypatch, mode, expected):
    """Simulate a knob update after or during measurement without touching the host."""
    config = SimpleConfig(
        parameter_ranges={"knob": (1, 2)}, fixed_parameters={}, max_iterations=1,
        post_tuning_windows=0, tuning_mode=mode, optimization_metric="throughput",
    )
    monkeypatch.setattr(module, "ParameterManager", lambda: SimpleNamespace(set_parameters=lambda values: True))
    monkeypatch.setattr(module, "LLMTuner", lambda *args, **kwargs: SimpleNamespace())
    monkeypatch.setattr(module, "get_new_parameter_names", lambda: set())
    monkeypatch.setattr(module, "get_selected_default_parameters", lambda selected: {"knob": 1})
    optimizer = module.SimpleDualLoopOptimizer(config, SimpleNamespace(pre_execute=lambda: True))
    monkeypatch.setattr(optimizer, "_measure_default_baseline_window", lambda: None)
    monkeypatch.setattr(optimizer, "_start_quick_tuner_request", lambda *args, **kwargs: None)
    monkeypatch.setattr(optimizer, "_maybe_start_reasoning_tuner_request", lambda *args: None)
    monkeypatch.setattr(optimizer, "_execute_window_simple", lambda iteration: BenchmarkMetrics(throughput=100))

    def apply_update(iteration):
        optimizer.current_parameters = {"knob": 2}
        return {}

    def measure_with_update(iteration):
        apply_update(iteration)
        return BenchmarkMetrics(throughput=100)

    monkeypatch.setattr(optimizer, "_wait_for_both_responses", apply_update)
    monkeypatch.setattr(optimizer, "_execute_window_and_monitor", measure_with_update)
    monkeypatch.setattr(optimizer, "_finish", lambda reason: reason)
    try:
        assert optimizer.run() == "completed"
        assert optimizer.current_parameters == {"knob": 2}
        assert optimizer.history[0]["parameters"] == {"knob": expected}
        assert optimizer.best_parameters == {"knob": expected}
    finally:
        optimizer.quick_executor.shutdown()
        optimizer.reasoning_executor.shutdown()
