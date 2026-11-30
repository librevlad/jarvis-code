import os
import sys
from jarvis_code import conf, db, orchestrator, project
from jarvis_code.tests.test_jarvis_code import env, make, Fake


def test_green_before_work_never_calls_executor(env):
    con, tmp = env
    rel = 'tests/acceptance/test_prework.py'
    task = {'key': 'prework', 'goal': 'must change behavior', 'files': ['calc.py'], 'accept': [rel]}
    p = make(con, tmp, [task], accept={rel: 'def test_prework():\n    assert True\n'})
    cfg = conf.load_project_config(p['path'], p['name'])
    cfg['test'] = f'"{sys.executable}" -m pytest tests/acceptance -q -p no:cacheprovider'
    cfg['review'] = 'off'
    fake = Fake({'calc.py': 'value = 1\n'})
    row = db.tasks(con, p['id'])[0]
    orchestrator.attempt(con, p, cfg, row, executor=fake, log=lambda *a: None)
    assert fake.models == []
    saved = db.task_row(con, row['id'])
    assert saved['state'] == 'needs_owner'
    assert 'приёмочные тесты проходят ещё до работы: проверять нечего' in saved['why']
    assert db.attempts(con, row['id']) == []
    assert sorted(os.listdir(project.wt_root(p['name']))) == ['_integration']
