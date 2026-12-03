"""Runner selection, summaries and write ordering require neither root nor API calls."""

import importlib
from pathlib import Path
import sys

import pytest

from optimizer.config import SimpleConfig

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
runner = importlib.import_module('run_concurrent_experiment')
eight = importlib.import_module('run_eight_knob_experiment')


@pytest.mark.parametrize('selection,kind', [('cpu', 'sysbench_cpu'), ('silo', 'silo')])
def test_selects_kind_not_hardcoded_workload_name(tmp_path, selection, kind):
    config = SimpleConfig(benchmark='multi', workloads=[
        {'name': 'compute', 'benchmark': 'sysbench_cpu'},
        {'name': 'database', 'benchmark': 'silo'},
    ])
    path = tmp_path / 'input.json'
    config.save(str(path))
    args = runner.build_parser().parse_args(['--config', str(path), '--workload', selection])
    selected = runner.load_config(args)
    assert len(selected.workloads) == 1
    assert selected.workloads[0]['benchmark'] == kind
    assert selected.workloads[0]['name'] in {'compute', 'database'}
    assert selected.max_iterations == config.max_iterations
    assert selected.llm_request_max_retries == 1


def test_cli_preserves_small_budget_and_changes_only_requested_settings():
    args = runner.build_parser('concurrent_cpu_silo_8knobs.json').parse_args([
        '--workload', 'silo', '--no-gist', '--iterations', '10', '--post-windows', '5',
    ])
    config = runner.load_config(args)
    assert config.max_iterations == 10 and config.post_tuning_windows == 5
    assert args.no_gist
    assert config.workloads[0]['options']['tailbench_threads'] == 2
    assert config.workloads[0]['options']['tailbench_qps'] == 1000
    assert config.fixed_parameters == {'scaling_governor': 'performance'}


def test_missing_workload_is_rejected(tmp_path):
    config = SimpleConfig(benchmark='multi', workloads=[{'name': 'only_cpu', 'benchmark': 'sysbench_cpu'}])
    path = tmp_path / 'input.json'
    config.save(str(path))
    args = runner.build_parser().parse_args(['--config', str(path), '--workload', 'silo'])
    with pytest.raises(ValueError, match='No matching'):
        runner.load_config(args)


@pytest.mark.parametrize('kind,metric,base,current,gain,reduction', [
    ('sysbench_cpu', 'throughput', 100, 120, 20, None),
    ('silo', 'latency_p99', 10, 5, 100, 50),
])
def test_single_workload_summary_uses_only_present_metrics(kind, metric, base, current, gain, reduction):
    config = SimpleConfig(benchmark='multi', max_iterations=1, post_tuning_windows=1,
                          workloads=[{'name': 'application', 'benchmark': kind}])
    history = []
    for number, value in enumerate([base, current, current]):
        ratio = value / base if kind == 'sysbench_cpu' else base / value
        history.append({'parameters': {'knob': number}, 'post_tuning_phase': number == 2,
                        'reward': ratio, 'metrics': {f'application.{metric}': value}})
    result = {'history_file': 'history.json', 'best_reward': 2, 'best_parameters': {}, 'total_time': 1}
    summary = runner.summarize(config, history, result)
    item = summary['workloads']['application']
    assert item['baseline'] == base and item['stable_mean'] == current
    assert item['paper_style_gain_pct'] == pytest.approx(gain)
    assert set(summary['workloads']) == {'application'}
    if reduction is not None:
        assert item['latency_reduction_pct'] == pytest.approx(reduction)


def test_summary_rejects_missing_windows():
    config = SimpleConfig(max_iterations=1, post_tuning_windows=1)
    with pytest.raises(RuntimeError, match='Incomplete'):
        runner.summarize(config, [], {})


@pytest.mark.parametrize('current_min,target_min,target_max,expected', [
    (90, 45, 70, ['scaling_governor', 'min_perf_pct', 'max_perf_pct']),
    (45, 90, 100, ['scaling_governor', 'max_perf_pct', 'min_perf_pct']),
])
def test_percentage_write_order_stays_valid(current_min, target_min, target_max, expected):
    params = {'min_perf_pct': target_min, 'max_perf_pct': target_max, 'scaling_governor': 'performance'}
    assert list(eight.ordered_parameters(params, current_min)) == expected
