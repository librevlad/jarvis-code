import sys
import pytest
from jarvis_code import planner
from jarvis_code.tests.test_planner import env

BROKEN = [
    ('def test_probe(jc_missing_fixture):\n    pass\n', 'jc_missing_fixture'),
    ('def test_probe():\n    assert jc_undefined_name\n', 'NameError'),
    ('import jc_missing_external_dependency\ndef test_probe():\n    assert True\n', 'jc_missing_external_dependency'),
    ('import calc\nvalue = calc.jc_absent\ndef test_probe():\n    assert True\n', 'calc'),
]

@pytest.mark.parametrize('body, marker', BROKEN)
def test_broken_test_is_not_valid_red(env, body, marker):
    con, p = env
    rel = 'tests/acceptance/test_probe.py'
    task = {'key': 'probe', 'goal': 'change another module', 'files': ['other.py'], 'new_files': ['other.py'], 'accept': [rel]}
    cfg = {'test': f'"{sys.executable}" -m pytest -q -p no:cacheprovider'}
    plan = {'tasks': [task], 'acceptance_files': {rel: body}}
    problems = planner.red(plan, p['path'], cfg)
    assert problems, 'broken acceptance must be returned for revision'
    assert marker in '\n'.join(problems)
    plan['acceptance_files'][rel] = 'def test_probe():\n    assert 1 == 2\n'
    assert planner.red(plan, p['path'], cfg) == []
    plan['tasks'][0]['files'] = ['calc.py']
    plan['tasks'][0]['new_files'] = []
    plan['acceptance_files'][rel] = 'from calc import jc_absent\ndef test_probe():\n    assert jc_absent() == 1\n'
    assert planner.red(plan, p['path'], cfg) == []
