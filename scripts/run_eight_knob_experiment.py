#!/usr/bin/env python3
"""Run the eight-knob protocol with full readback auditing and raw-state restoration."""

from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import time
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import run_concurrent_experiment as runner

from optimizer.benchmarks.benchmark_manager import BenchmarkManager
from optimizer.dual_loop_optimizer import SimpleDualLoopOptimizer
from optimizer.parameter_manager import ParameterManager

SCALARS = {name: '/sys/kernel/debug/sched/' + name for name in (
    'min_granularity_ns', 'latency_ns', 'wakeup_granularity_ns', 'migration_cost_ns')}
SCALARS.update({
    'napi_busy_poll': '/proc/sys/net/core/busy_poll',
    'min_perf_pct': '/sys/devices/system/cpu/intel_pstate/min_perf_pct',
    'max_perf_pct': '/sys/devices/system/cpu/intel_pstate/max_perf_pct',
})
DEPTHS = {'POLL': 0, 'C1': 1, 'C1E': 2, 'C3': 3, 'C6': 6, 'unlimited': 100}


def ordered_parameters(parameters, current_min):
    """Keep min <= max throughout a valid two-limit transition."""
    upper = parameters.get('max_perf_pct', 100)
    order = ['scaling_governor']
    order += ['min_perf_pct', 'max_perf_pct'] if upper < current_min else ['max_perf_pct', 'min_perf_pct']
    order += [name for name in parameters if name not in order]
    return {name: parameters[name] for name in order if name in parameters}


def run_guarded(config, output_root, key_file, *, skip_gist=False):
    """Audit the observed baseline and every update; independently restore all captured files."""
    source_paths = [runner.REPO_ROOT / f'reproduction/configs/common/{name}/sematune_app.json'
                    for name in ('sysbench_cpu_tput', 'silo_hi_p99')]
    sources = [json.loads(path.read_text()) for path in source_paths]
    expected = dict(sources[0]['parameter_ranges'])
    expected.update(min_perf_pct=[45, 100], max_perf_pct=[45, 100])
    if sources[0]['parameter_ranges'] != sources[1]['parameter_ranges']:
        raise ValueError('Original CPU/Silo knob ranges disagree')
    if config.to_dict()['parameter_ranges'] != expected:
        raise ValueError('Use the original eight-knob ranges with both percentage limits adapted to 45–100')
    if set(config.parameters_to_tune or expected) != set(sources[0]['parameters_to_tune']):
        raise ValueError('Exactly the original eight tunable parameters are required')
    if config.fixed_parameters != {'scaling_governor': 'performance'}:
        raise ValueError('This protocol requires a fixed performance governor')

    cpu = Path('/sys/devices/system/cpu')
    state_paths = sorted(cpu.glob('cpu[0-9]*/cpuidle/state*/disable'))
    governors = sorted(cpu.glob('cpufreq/policy*/scaling_governor'))
    freq_paths = sorted(cpu.glob('cpufreq/policy*/scaling_min_freq')) + sorted(cpu.glob('cpufreq/policy*/scaling_max_freq'))
    paths = [Path(path) for path in SCALARS.values()] + state_paths + governors + freq_paths
    if not state_paths or not governors:
        raise RuntimeError('CPU idle-state and governor interfaces are required')
    snapshot = {str(path): path.read_text().strip() for path in paths}
    state_names = {str(path): (path.parent / 'name').read_text().strip().upper() for path in state_paths}
    if not all(snapshot[str(path)] == '0' for path in state_paths) or set(state_names.values()) - DEPTHS.keys():
        raise RuntimeError('This baseline protocol requires supported idle states, all initially enabled')
    if max(DEPTHS[name] for name in state_names.values()) != DEPTHS['C6']:
        raise RuntimeError('The baseline C6 label requires C6 to be the deepest available state')
    baseline = {name: int(snapshot[path]) for name, path in SCALARS.items()}
    baseline.update(cstate_max='C6', scaling_governor='performance')
    failure = None
    original_result_dir = config.results_dir
    original_set = ParameterManager.set_parameters
    original_baseline = SimpleDualLoopOptimizer._measure_default_baseline_window
    original_window = BenchmarkManager.execute_window
    original_start = BenchmarkManager.pre_execute

    def read_state():
        """Read exposed controls, including per-policy frequency bounds affected by global limits."""
        return {str(path): path.read_text().strip() for path in paths}

    def audited_set(self, parameters):
        """Reject invalid proposals and stop scoring if writes fail or read back differently."""
        nonlocal failure
        if any(isinstance(value, dict) for value in parameters.values()):
            raise ValueError('This full-host protocol expects scalar values, not per-core overrides')
        values = dict(parameters)
        record = {'timestamp': time.time(), 'requested': values, 'before': read_state()}
        invalid = []
        for name, value in values.items():
            if name == 'scaling_governor':
                if value != 'performance':
                    invalid.append(name)
            elif name == 'cstate_max':
                if value not in expected[name] + ['unlimited']:
                    invalid.append(name)
            elif name not in expected:
                invalid.append(name)
            else:
                low, high = expected[name]
                if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
                    invalid.append(name)
        lower = values.get('min_perf_pct', int(record['before'][SCALARS['min_perf_pct']]))
        upper = values.get('max_perf_pct', int(record['before'][SCALARS['max_perf_pct']]))
        if invalid or lower > upper:
            record.update(success=False, error=f'Invalid values: {invalid}' if invalid else 'min_perf_pct exceeds max_perf_pct')
        else:
            current_min = int(record['before'][SCALARS['min_perf_pct']])
            record['success'] = original_set(self, ordered_parameters(values, current_min))
            record['after'] = read_state()
            mismatches = {}
            for name, value in values.items():
                if name in SCALARS and record['after'][SCALARS[name]] != str(value):
                    mismatches[name] = record['after'][SCALARS[name]]
                if name == 'scaling_governor' and any(record['after'][str(p)] != value for p in governors):
                    mismatches[name] = 'governor readback differs'
                if name == 'cstate_max':
                    for path, state in state_names.items():
                        disabled = '1' if DEPTHS[state] > DEPTHS[value] else '0'
                        if record['after'][path] != disabled:
                            mismatches[path] = record['after'][path]
            if mismatches:
                record.update(success=False, readback_mismatches=mismatches)
        if not record['success']:
            failure = record
            print('PARAMETER_AUDIT_FAILED ' + json.dumps(record), flush=True)
        with (Path(config.results_dir) / 'parameter_readback.jsonl').open('a') as output:
            output.write(json.dumps(record) + '\n')
        return record['success']

    def settled_start(self):
        """Keep CPU-only startup age comparable to the existing twenty-second Silo startup."""
        start = time.monotonic()
        ready = original_start(self)
        time.sleep(max(0, 20 - (time.monotonic() - start)))
        return ready

    def measured_baseline(self):
        """Replace controller defaults with the observed host state plus the fixed governor."""
        if not self.param_manager.set_parameters(baseline):
            raise RuntimeError('Cannot establish verified baseline')
        self.current_parameters = baseline.copy()
        root = Path(config.results_dir)
        (root / 'original_controls.json').write_text(json.dumps(snapshot, indent=2))
        (root / 'baseline_parameters.json').write_text(json.dumps(baseline, indent=2))
        return original_baseline(self)

    def checked_window(self, window_number, duration):
        """Never measure after a failed/clamped update or a governor change."""
        if failure:
            raise RuntimeError('Previous knob update failed its readback audit')
        if any(path.read_text().strip() != 'performance' for path in governors):
            raise RuntimeError('Governor changed during experiment')
        return original_window(self, window_number, duration)

    try:
        with patch.object(ParameterManager, 'set_parameters', audited_set), \
             patch.object(SimpleDualLoopOptimizer, '_measure_default_baseline_window', measured_baseline), \
             patch.object(BenchmarkManager, 'execute_window', checked_window), \
             patch.object(BenchmarkManager, 'pre_execute', settled_start):
            summary = runner.run_experiment(config, output_root, key_file, skip_gist=skip_gist)
        if failure:
            raise RuntimeError('At least one knob update failed verification')
        return summary
    finally:
        errors = []

        def write(path, value):
            """Attempt every restoration even if another control could not be restored."""
            try:
                if Path(path).read_text().strip() != value:
                    Path(path).write_text(value)
            except OSError as exc:
                errors.append(f'{path}: {exc}')

        write(SCALARS['min_perf_pct'], '45')
        write(SCALARS['max_perf_pct'], '100')
        for path in governors:
            write(str(path), snapshot[str(path)])
        write(SCALARS['max_perf_pct'], snapshot[SCALARS['max_perf_pct']])
        write(SCALARS['min_perf_pct'], snapshot[SCALARS['min_perf_pct']])
        for policy in sorted(cpu.glob('cpufreq/policy*')):
            low, high = policy / 'scaling_min_freq', policy / 'scaling_max_freq'
            if str(low) in snapshot and str(high) in snapshot:
                write(str(low), (policy / 'cpuinfo_min_freq').read_text().strip())
                write(str(high), snapshot[str(high)])
                write(str(low), snapshot[str(low)])
        for name, path in SCALARS.items():
            if name not in {'min_perf_pct', 'max_perf_pct'}:
                write(path, snapshot[path])
        for path in state_paths:
            write(str(path), snapshot[str(path)])
        actual = read_state()
        mismatches = {path: {'expected': value, 'actual': actual[path]}
                      for path, value in snapshot.items() if actual[path] != value}
        report = {
            'checked_at': datetime.now(timezone.utc).isoformat(),
            'all_controls_restored': not errors and not mismatches,
            'controls_checked': len(snapshot), 'errors': errors, 'mismatches': mismatches,
            'baseline_parameters': baseline, 'knob_write_failure': failure,
            'range_adaptations': {'min_perf_pct': [45, 100], 'max_perf_pct': [45, 100]},
            'range_sources': [str(path.relative_to(runner.REPO_ROOT)) for path in source_paths],
        }
        if config.results_dir != original_result_dir:
            root = Path(config.results_dir)
            (root / 'original_controls.json').write_text(json.dumps(snapshot, indent=2))
            (root / 'eight_knob_protocol.json').write_text(json.dumps(report, indent=2))
            if errors or mismatches or failure:
                manifest = json.loads((root / 'run_manifest.json').read_text())
                manifest['status'] = 'failed'
                (root / 'run_manifest.json').write_text(json.dumps(manifest, indent=2))
        print('ALL_CONTROLS_RESTORED', report['all_controls_restored'], 'count=', len(snapshot), flush=True)
        if errors or mismatches:
            raise RuntimeError(f'Raw-state restoration failed: {errors}; {mismatches}')


def main():
    """Choose CPU-only, Silo-only, or joint tuning with the same baseline protocol."""
    parser = runner.build_parser('concurrent_cpu_silo_8knobs.json')
    parser.description = __doc__
    args = parser.parse_args()
    run_guarded(runner.load_config(args), args.output_root, args.key_file, skip_gist=args.no_gist)


if __name__ == '__main__':
    main()
