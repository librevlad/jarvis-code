import os
import sys
import pytest
from jarvis_code import gates

BAD = [
    'def test_probe():\n    assert False\n',
    'import pytest\n@pytest.mark.skip(reason="blocked")\ndef test_probe():\n    pass\n',
    'import pytest\n@pytest.mark.skipif(True, reason="blocked")\ndef test_probe():\n    pass\n',
    'import pytest\npytest.importorskip("jc_missing_acceptance_dependency")\ndef test_probe():\n    pass\n',
    'import pytest\n@pytest.mark.xfail(reason="pending")\ndef test_probe():\n    assert False\n',
    'import jc_missing_acceptance_dependency\ndef test_probe():\n    pass\n',
    '# no collected tests\n',
    'def test_probe(jc_missing_fixture):\n    pass\n',
]

@pytest.mark.parametrize('body', BAD)
def test_g2_checks_acceptance_outside_project_discovery(tmp_path, body):
    unit = tmp_path / 'test_unit.py'
    unit.write_text('def test_unit():\n    assert True\n', encoding='utf-8')
    rel = 'tests/acceptance/test_probe.py'
    target = tmp_path / rel
    target.parent.mkdir(parents=True)
    target.write_text(body, encoding='utf-8')
    cfg = {'test': f'"{sys.executable}" -m pytest test_unit.py -q -p no:cacheprovider', 'timeouts': {'test': 60}}
    problems, tail = gates.g2({'accept': [rel]}, cfg, str(tmp_path))
    assert problems, (body, tail)
    assert rel in '\n'.join(problems)


def test_outcomes_report_and_cleanup(tmp_path):
    run = getattr(gates, 'acceptance_outcomes', None)
    assert callable(run), 'acceptance_outcomes must report executed tests'
    rel = 'tests/acceptance/test_report.py'
    target = tmp_path / rel
    target.parent.mkdir(parents=True)
    target.write_text('import pytest\ndef test_ok():\n    assert True\ndef test_bad():\n    assert False, "expected failure"\n@pytest.mark.skip(reason="blocked")\ndef test_skip():\n    pass\ndef test_error(jc_missing_fixture):\n    pass\n', encoding='utf-8')
    result = run(sys.executable, [rel], str(tmp_path), 60, env=dict(os.environ))
    rows = {t['name']: t for t in result['tests']}
    assert {name: rows[name]['outcome'] for name in rows} == {'test_ok': 'passed', 'test_bad': 'failed', 'test_skip': 'skipped', 'test_error': 'error'}
    assert all(t['file'] == rel for t in rows.values())
    assert 'expected failure' in rows['test_bad']['message']
    assert result['rc'] == 1 and result['tail']
    assert result['collection_errors'] == []
    assert not list((tmp_path / '.jc').glob('*.xml'))
    target.write_text('import jc_missing_acceptance_dependency\n', encoding='utf-8')
    result = run(sys.executable, [rel], str(tmp_path), 60)
    assert result['collection_errors']
    assert result['collection_errors'][0]['file'] == rel
    assert 'ModuleNotFoundError' in result['collection_errors'][0]['message']
    assert not list((tmp_path / '.jc').glob('*.xml'))
