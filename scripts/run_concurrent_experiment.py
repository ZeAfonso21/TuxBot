#!/usr/bin/env python3
"""Run selected workloads with Gemini, save comparable metrics, and restore governors.

For the eight-knob protocol and full raw-state restoration, use the companion
run_eight_knob_experiment.py. This runner alone restores governors only.
"""

import argparse
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import shutil
import signal
import statistics
import sys
import tempfile

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / 'src'))

from optimizer.benchmarks.benchmark_manager import BenchmarkManager
from optimizer.benchmarks.multi_application import TARGETS
from optimizer.config import SimpleConfig
from optimizer.dual_loop_optimizer import SimpleDualLoopOptimizer


def build_parser(default_config='concurrent_cpu_silo.json'):
    """Share experiment selection options with the full-state eight-knob runner."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, default=REPO_ROOT / 'config' / default_config)
    parser.add_argument('--workload', choices=['all', 'cpu', 'silo'], default='all')
    parser.add_argument('--output-root', type=Path, default=REPO_ROOT / 'results')
    parser.add_argument('--key-file', type=Path, default=Path('/work_dir/GEMINI_API_KEY'),
                        help='Used only when GEMINI_API_KEY is unset; contents are never logged')
    parser.add_argument('--iterations', type=int)
    parser.add_argument('--post-windows', type=int)
    parser.add_argument('--window-duration', type=int)
    parser.add_argument('--tuning-mode', choices=['outside-of-window', 'in-window'])
    parser.add_argument('--no-gist', action='store_true', help='Skip the extra end-of-run LLM summary request')
    return parser


def load_config(args):
    """Select workload kinds, preserving their configured names and launch settings."""
    config = SimpleConfig.load(str(args.config))
    if config.benchmark != 'multi':
        raise ValueError('This runner requires a BenchmarkManager config (benchmark="multi")')
    if args.workload != 'all':
        kind = 'sysbench_cpu' if args.workload == 'cpu' else 'silo'
        config.workloads = [spec for spec in config.workloads if spec['benchmark'] == kind]
    if not config.workloads:
        raise ValueError('No matching workloads in the selected config')
    for argument, attribute in [('iterations', 'max_iterations'), ('post_windows', 'post_tuning_windows'),
                                ('window_duration', 'window_duration'), ('tuning_mode', 'tuning_mode')]:
        value = getattr(args, argument)
        if value is not None:
            setattr(config, attribute, value)
    if config.post_tuning_windows < 1:
        raise ValueError('At least one frozen window is required for this experiment summary')
    # Bound provider failures rather than issuing repeated expensive requests.
    config.llm_request_max_retries = 1
    config.llm_request_timeout_seconds = 60
    config.llm_gist_max_retries = 1
    config.llm_gist_timeout_seconds = 30
    return config


def summarize(config, history, result):
    """Report each target separately, including the paper's ratio-based improvement."""
    if len(history) != 1 + config.max_iterations + config.post_tuning_windows:
        raise RuntimeError('Incomplete measurement history')
    stable = [entry for entry in history if entry['post_tuning_phase']]
    if len(stable) != config.post_tuning_windows:
        raise RuntimeError('Incorrect frozen-window count')
    workloads = {}
    for spec in config.workloads:
        name = spec['name']
        metric, direction, unit = TARGETS[spec['benchmark']]
        key = f'{name}.{metric}'
        baseline = history[0]['metrics'][key]
        samples = [entry['metrics'][key] for entry in stable]
        mean = statistics.mean(samples)
        ratio = mean / baseline if direction == 'maximize' else baseline / mean
        workloads[name] = {
            'benchmark': spec['benchmark'], 'metric': metric, 'unit': unit,
            'baseline': baseline, 'stable_mean': mean, 'stable_samples': samples,
            'paper_style_gain_pct': 100 * (ratio - 1),
        }
        if direction == 'minimize':
            workloads[name]['latency_reduction_pct'] = 100 * (1 - mean / baseline)
    return {
        'results_dir': config.results_dir, 'history_file': result['history_file'],
        'workloads': workloads,
        'stable_balanced_score_mean': statistics.mean(entry['reward'] for entry in stable),
        'best_reward': result['best_reward'], 'best_parameters': result['best_parameters'],
        'baseline_parameters': history[0]['parameters'],
        'stable_parameters': [entry['parameters'] for entry in stable],
        'applied_responses': {
            agent: sum(entry.get('tuner_timing', {}).get(agent, {}).get('parameters_applied_timestamp') is not None
                       for entry in history) for agent in ('quick', 'reasoning')
        },
        'total_time_seconds': result['total_time'],
    }


def run_experiment(config, output_root, key_file, *, skip_gist=False):
    """Run one fresh-baseline experiment and restore every original CPU governor."""
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s: %(message)s')
    logging.getLogger('httpx').setLevel(logging.WARNING)
    logging.getLogger('httpcore').setLevel(logging.WARNING)
    os.environ.setdefault('OS_PARAM_TUNING_ROOT', str(REPO_ROOT))
    if not os.environ.get('GEMINI_API_KEY'):
        os.environ['GEMINI_API_KEY'] = key_file.read_text().strip()
    if not os.environ['GEMINI_API_KEY']:
        raise ValueError('API key is empty')
    config.validate()
    output_root.mkdir(parents=True, exist_ok=True)
    config.results_dir = tempfile.mkdtemp(prefix='concurrent_experiment_', dir=output_root)
    root = Path(config.results_dir)
    snapshot = {str(path): path.read_text().strip()
                for path in Path('/sys/devices/system/cpu/cpufreq').glob('policy*/scaling_governor')}
    if not snapshot:
        raise RuntimeError('No CPU governors available')
    (root / 'original_governors.json').write_text(json.dumps(snapshot, indent=2))
    provenance = root / 'provenance'
    provenance.mkdir()
    for name in ['run_concurrent_experiment.py', 'run_eight_knob_experiment.py']:
        shutil.copy2(REPO_ROOT / 'scripts' / name, provenance / name)
    manifest = {
        'status': 'starting', 'started_at': datetime.now(timezone.utc).isoformat(),
        'results_dir': str(root), 'hostname': os.uname().nodename, 'kernel': os.uname().release,
        'governors_restored': False, 'gist_skipped': skip_gist,
    }
    print('EXPERIMENT_RESULTS ' + str(root), flush=True)

    def interrupt(signum, frame):
        """Allow optimizer cleanup and the outer restoration guard to handle SIGTERM."""
        raise KeyboardInterrupt

    previous_handler = signal.signal(signal.SIGTERM, interrupt)
    manager = None
    try:
        manager = BenchmarkManager(config)
        config.save(str(root / 'effective_config.json'))
        manifest['status'] = 'running'
        (root / 'run_manifest.json').write_text(json.dumps(manifest, indent=2))
        optimizer = SimpleDualLoopOptimizer(config, manager)
        if skip_gist:
            optimizer.reasoning_tuner.generate_gist = lambda history: ''
        result = optimizer.run()
        (root / 'optimizer_result.json').write_text(json.dumps(result, indent=2))
        if result['terminated_reason'] != 'completed':
            raise RuntimeError(f"Optimizer terminated: {result['terminated_reason']}")
        for entry in optimizer.history:
            metrics = entry['metrics']
            ratios = [metrics[f"{spec['name']}.normalized"] for spec in config.workloads]
            if metrics['balanced_score'] != min(ratios):
                raise RuntimeError('Combined score does not match the observed targets')
            host = entry.get('system_metrics', {})
            if host.get('cpu_load_socket0_pct') is None or host.get('perf_metrics', {}).get('instructions', 0) <= 0:
                raise RuntimeError('Missing host CPU/perf measurements')
        summary = summarize(config, optimizer.history, result)
        (root / 'summary.json').write_text(json.dumps(summary, indent=2))
        manifest['status'] = 'completed'
        print('EXPERIMENT_COMPLETE ' + json.dumps(summary), flush=True)
        return summary
    except BaseException as exc:
        manifest['status'] = 'failed'
        manifest['error_type'] = type(exc).__name__
        raise
    finally:
        try:
            if manager is not None:
                manager.cleanup()
        finally:
            errors = []
            for path, value in snapshot.items():
                try:
                    Path(path).write_text(value)
                except OSError as exc:
                    errors.append(f'{path}: {exc}')
            manifest['governors_restored'] = not errors and all(
                Path(path).read_text().strip() == value for path, value in snapshot.items())
            if not manifest['governors_restored']:
                manifest['status'] = 'failed'
            manifest['finished_at'] = datetime.now(timezone.utc).isoformat()
            (root / 'run_manifest.json').write_text(json.dumps(manifest, indent=2))
            signal.signal(signal.SIGTERM, previous_handler)
            if not manifest['governors_restored']:
                raise RuntimeError(f'Governor restoration failed: {errors}')
            print('ORIGINAL_GOVERNORS_RESTORED', flush=True)


def main():
    """Run the governor-only or explicitly configured experiment from the CLI."""
    args = build_parser().parse_args()
    config = load_config(args)
    if (set(config.parameter_ranges) | set(config.fixed_parameters)) - {'scaling_governor'}:
        raise ValueError('This entry point restores governors only; use run_eight_knob_experiment.py')
    run_experiment(config, args.output_root, args.key_file, skip_gist=args.no_gist)


if __name__ == '__main__':
    main()
