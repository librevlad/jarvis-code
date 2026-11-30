import json
from pathlib import Path
from jarvis_code import conf, db, gitops, orchestrator, review
from jarvis_code.tests.test_jarvis_code import env, make, ADD, Fake, GOOD_ADD, ACCEPT_VERDICT


def test_mode_review_quorum_and_unchanged_gates(env, monkeypatch):
    con, tmp = env
    p = make(con, tmp, [ADD])
    config_path = Path(p['path']) / conf.PROJECT_FILE
    cfg = json.loads(config_path.read_text(encoding='utf-8'))
    cfg.update(mode='deep', reviewers=['r1/x', 'r1/x', 'r2/y', 'r3/z'])
    config_path.write_text(json.dumps(cfg), encoding='utf-8')
    # Configuration belongs to the owner; keep the fixture checkout clean.
    gitops.git(['add', conf.PROJECT_FILE], p['path'])
    gitops.git(['commit', '-q', '-m', 'test mode'], p['path'])
    row = db.tasks(con, p['id'])[0]
    # Empty stored mode must follow the project, including tasks created earlier.
    if 'mode' in row.keys():
        con.execute("update task set mode='' where id=?", (row['id'],))
    calls = []
    def one_answer(model, *args, **kwargs):
        calls.append(model)
        if model == 'r1/x':
            return ACCEPT_VERDICT
        raise RuntimeError('quota')
    before = gitops.head(str(Path(conf.WT_DIR) / 'demo' / '_integration'))
    orchestrator.run(con, 'demo', executor=Fake({'calc.py': GOOD_ADD}), reviewer=one_answer, max_tasks=1, log=lambda *_: None)
    row = db.task_row(con, row['id'])
    assert row['state'] == 'waiting_quota', 'DEEP cannot accept one positive opinion'
    assert calls == ['r1/x', 'r2/y', 'r3/z']
    assert db.attempts(con, row['id'])[-1]['outcome'] == 'quota'
    assert gitops.head(str(Path(conf.WT_DIR) / 'demo' / '_integration')) == before
    task = orchestrator.task_dict(row)
    monkeypatch.setattr(review, 'build', lambda *a, **k: 'test prompt')
    calls.clear()
    def two_answers(model, *args, **kwargs):
        calls.append(model)
        return ACCEPT_VERDICT
    result = review.review(task, cfg, p['path'], 'HEAD', 'm1', asker=two_answers, need=2)
    assert result['verdict'] == 'accept'
    assert calls == ['r1/x', 'r2/y']
    def parsed(text):
        return {'verdict': 'fix' if text == 'second' else 'accept', 'fixes': ['fix-' + text], 'risks': ['risk-' + text]}
    monkeypatch.setattr(review, 'parse', parsed)
    result = review.review(task, cfg, p['path'], 'HEAD', 'm1', asker=lambda model, *a, **k: 'first' if model == 'r1/x' else 'second', need=2)
    assert result['verdict'] == 'fix'
    assert {'fix-first', 'fix-second'} <= set(result['fixes'])
    assert {'risk-first', 'risk-second'} <= set(result['risks'])


def test_fast_skips_reviewer_but_critical_does_not(env):
    con, tmp = env
    p = make(con, tmp, [dict(ADD, mode='fast')])
    calls = []
    def reviewer(*args, **kwargs):
        calls.append(args[0])
        return ACCEPT_VERDICT
    orchestrator.run(con, 'demo', executor=Fake({'calc.py': GOOD_ADD}), reviewer=reviewer, max_tasks=1, log=lambda *_: None)
    assert calls == [], 'FAST must not call an optional reviewer'
    row = db.tasks(con, p['id'])[0]
    assert row['state'] == 'accepted'
    from jarvis_code import project
    test_path = 'tests/acceptance/test_critical_mode.py'
    project.import_plan(con, p, {'acceptance_files': {test_path: 'from calc import add\n\ndef test_critical():\n    assert add(2, 3) == 7\n'}, 'tasks': [
        {'key': 'critical_mode', 'title': 'critical', 'goal': 'Return 7', 'files': ['calc.py'], 'accept': [test_path], 'mode': 'fast', 'critical': True}]})
    def unavailable(*args, **kwargs):
        calls.append(args[0])
        raise RuntimeError('quota')
    code = 'def add(a, b):\n    return a + b\n'
    # Isolate reviewer dispatch here; real gates are covered by the regression suite.
    from jarvis_code import gates
    from unittest.mock import patch
    with patch.object(gates, 'g2', return_value=([], 'passed')):
        orchestrator.run(con, 'demo', only='critical_mode', executor=Fake({'calc.py': code + '\n# critical revision\n'}), reviewer=unavailable, max_tasks=1, log=lambda *_: None)
    rows = {r['key']: r for r in db.tasks(con, p['id'])}
    assert calls
    assert rows['critical_mode']['state'] == 'waiting_quota'
