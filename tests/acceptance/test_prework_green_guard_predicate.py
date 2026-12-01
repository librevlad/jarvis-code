import os
import sys
from copy import deepcopy

from jarvis_code import gates
from jarvis_code.orchestrator import prework_green


def test_prework_green_requires_complete_passing_evidence(tmp_path, monkeypatch):
    files = ['tests/acceptance/test_one.py', 'tests/acceptance/test_two.py']
    for rel in files:
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('import os\ndef test_ok():\n    assert os.environ.get("JC_PREWORK_PROBE") == "yes"\n', encoding='utf-8')
    cfg = {'test': f'"{sys.executable}" -m pytest tests/acceptance -q -p no:cacheprovider', 'timeouts': {'test': 37}}
    e = dict(os.environ, JC_PREWORK_PROBE='yes')
    original = gates.acceptance_outcomes
    calls = []

    def observed(python, selected, cwd, timeout, env=None):
        calls.append((python, list(selected), cwd, timeout, env))
        return original(python, selected, cwd, timeout, env=env)

    monkeypatch.setattr(gates, 'acceptance_outcomes', observed)
    assert prework_green(cfg, files, str(tmp_path), e=e) is True
    assert calls
    assert set(f for call in calls for f in call[1]) == set(files)
    for python, selected, cwd, timeout, passed_env in calls:
        assert python.strip('"') == sys.executable
        assert cwd == str(tmp_path)
        assert timeout == 37
        assert passed_env == e
    assert not list((tmp_path / '.jc').glob('acceptance-*.xml'))

    good = {'rc': 0, 'tail': '', 'collection_errors': [], 'tests': [
        {'file': rel, 'name': 'test_ok', 'outcome': 'passed', 'message': ''}
        for rel in files
    ]}
    current = deepcopy(good)
    probes = []

    def evidence(python, selected, cwd, timeout, env=None):
        probes.append(list(selected))
        result = deepcopy(current)
        result['tests'] = [t for t in result['tests'] if t['file'] in selected]
        return result

    monkeypatch.setattr(gates, 'acceptance_outcomes', evidence)
    assert prework_green(cfg, files, str(tmp_path), e=e) is True
    bad_reports = []
    for rc in (1, 2, 3, 4, 5, None):
        report = deepcopy(good)
        report['rc'] = rc
        bad_reports.append(report)
    report = deepcopy(good)
    report['collection_errors'] = [{'file': files[1], 'message': 'collection failure'}]
    bad_reports.append(report)
    for remaining in ([], good['tests'][:1]):
        report = deepcopy(good)
        report['tests'] = deepcopy(remaining)
        bad_reports.append(report)
    for outcome in ('failed', 'skipped', 'error', 'xfailed', 'unknown'):
        report = deepcopy(good)
        report['tests'][1]['outcome'] = outcome
        bad_reports.append(report)
    for report in bad_reports:
        current = report
        assert prework_green(cfg, files, str(tmp_path), e=e) is False, report

    current = deepcopy(good)
    probes.clear()
    assert prework_green(cfg, [], str(tmp_path), e=e) is False
    assert probes == []
    other_cfg = dict(cfg, test='custom-test-command')
    assert prework_green(other_cfg, files, str(tmp_path), e=e) is False
    assert probes == []
