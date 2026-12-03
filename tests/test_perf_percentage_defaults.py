"""Performance-limit initialization tests without accessing or changing the host."""

import builtins

import pytest

from optimizer import parameter_manager as module


@pytest.fixture
def limits(tmp_path, monkeypatch):
    """Redirect the two sysfs reads into temporary files and isolate the snapshot."""
    monkeypatch.setattr(module, '_PERF_PERCENT_DEFAULT_SNAPSHOT', None)
    real_open = builtins.open

    def read_limit(path, *args, **kwargs):
        prefix = '/sys/devices/system/cpu/intel_pstate/'
        if str(path).startswith(prefix):
            path = tmp_path / str(path).removeprefix(prefix)
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(module, 'open', read_limit, raising=False)
    return tmp_path


def test_live_limits_replace_zero_default_and_survive_later_changes(limits, monkeypatch):
    (limits / 'min_perf_pct').write_text('45\n')
    (limits / 'max_perf_pct').write_text('100\n')
    monkeypatch.setattr(module, 'get_system_defaults_for_new_parameters', lambda: {})
    assert module.get_selected_default_parameters({'min_perf_pct', 'max_perf_pct'}) == {
        'min_perf_pct': 45, 'max_perf_pct': 100,
    }
    (limits / 'min_perf_pct').write_text('80\n')
    (limits / 'max_perf_pct').write_text('90\n')
    assert module.get_selected_default_parameters({'min_perf_pct', 'max_perf_pct'}) == {
        'min_perf_pct': 45, 'max_perf_pct': 100,
    }
    defaults = module.get_perf_percentage_defaults()
    defaults['min_perf_pct'] = 0
    assert module.get_perf_percentage_defaults()['min_perf_pct'] == 45


def test_reset_uses_the_original_limit_snapshot(limits, monkeypatch):
    (limits / 'min_perf_pct').write_text('45')
    (limits / 'max_perf_pct').write_text('100')
    module.get_perf_percentage_defaults()
    (limits / 'min_perf_pct').write_text('90')
    monkeypatch.setattr(module, 'get_system_defaults_for_new_parameters', lambda: {})
    applied = []

    class Manager:
        def set_parameters(self, values):
            applied.append(values)
            return True

    assert module.reset_selected_parameters_to_defaults(Manager(), {'min_perf_pct', 'max_perf_pct'})
    assert applied == [{'min_perf_pct': 45, 'max_perf_pct': 100}]


def test_missing_driver_retains_legacy_fallback(limits):
    assert module.get_perf_percentage_defaults() == {'min_perf_pct': 0, 'max_perf_pct': 100}


@pytest.mark.parametrize('minimum,maximum', [('101', '100'), ('90', '80'), ('bad', '100')])
def test_invalid_live_limits_are_not_silently_replaced(limits, minimum, maximum):
    (limits / 'min_perf_pct').write_text(minimum)
    (limits / 'max_perf_pct').write_text(maximum)
    with pytest.raises(ValueError):
        module.get_perf_percentage_defaults()
    assert module._PERF_PERCENT_DEFAULT_SNAPSHOT is None
