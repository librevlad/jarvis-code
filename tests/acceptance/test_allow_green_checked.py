import sys
import pytest
from jarvis_code import db, planner, project
from jarvis_code.tests.test_planner import env

@pytest.mark.parametrize('body', [
    'def test_probe():\n    assert False\n',
    'def test_probe(jc_missing_fixture):\n    pass\n',
    'import pytest\n@pytest.mark.skip(reason="blocked")\ndef test_probe():\n    pass\n',
    'import pytest\n@pytest.mark.xfail(reason="pending")\ndef test_probe():\n    assert False\n',
    'import jc_missing_external_dependency\ndef test_probe():\n    pass\n',
    '# empty\n',
])
def test_allow_green_still_requires_passing_tests(env, body):
    con, p = env
    rel = 'tests/acceptance/test_probe.py'
    task = {'key': 'probe', 'title': 'probe', 'goal': 'refactor', 'files': ['calc.py'], 'accept': [rel], 'allow_green': True}
    plan = {'tasks': [task], 'acceptance_files': {rel: body}}
    cfg = {'test': f'"{sys.executable}" -m pytest -q -p no:cacheprovider'}
    assert planner.red(plan, p['path'], cfg)
    plan['acceptance_files'][rel] = 'def test_probe():\n    assert True\n'
    assert planner.red(plan, p['path'], cfg) == []


def test_allow_green_persists_and_is_visible(env):
    con, p = env
    rel = 'tests/acceptance/test_green.py'
    task = {'key': 'green', 'title': 'green', 'goal': 'refactor', 'files': ['calc.py'], 'accept': [rel], 'allow_green': True}
    plan = {'tasks': [task], 'acceptance_files': {rel: 'def test_green():\n    assert True\n'}}
    ids = project.import_plan(con, p, plan)
    saved = dict(db.task_row(con, ids[0]))
    assert saved.get('allow_green') == 1
    text = planner.summary_md({'plan': plan, 'request': 'refactor', 'planner': 'fake', 'critic': None})
    assert 'без красной проверки' in text
    default_id = project.add_task(con, p, 'normal', 'normal', 'normal', files=['calc.py'], accept=[rel])
    assert dict(db.task_row(con, default_id))['allow_green'] == 0
