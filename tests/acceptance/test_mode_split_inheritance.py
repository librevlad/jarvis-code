from jarvis_code import db, orchestrator, planner, project, review
from jarvis_code.tests.test_planner import env, Asker, cfg_of, plan_text


def test_split_uses_parent_mode_even_when_model_requests_another(env):
    con, p = env
    original = 'tests/acceptance/test_parent_mode.py'
    first_test = 'tests/acceptance/test_first_mode.py'
    project.import_plan(con, p, {'acceptance_files': {original: 'from calc import add\n\ndef test_parent():\n    assert add(2, 3) == 6\n'}, 'tasks': [
        {'key': 'parent_mode', 'title': 'parent', 'goal': 'Change add', 'files': ['calc.py'], 'accept': [original], 'mode': 'fast'}]})
    parent = orchestrator.task_dict(db.tasks(con, p['id'])[0])
    children = [
        {'key': 'parent_mode-1', 'title': 'first', 'goal': 'First part', 'files': ['calc.py'], 'accept': [first_test], 'mode': 'deep'},
        {'key': 'parent_mode-2', 'title': 'last', 'goal': 'Original condition', 'files': ['calc.py'], 'accept': [original], 'depends': ['parent_mode-1'], 'mode': 'normal'}]
    answer = plan_text(children, {first_test: 'from calc import add\n\ndef test_first():\n    assert add(1, 1) == 3\n'})
    asker = Asker([answer])
    keys = planner.split(con, p, parent, cfg_of(p, mode='deep'), asker=asker, log=lambda *_: None)
    rows = {r['key']: dict(r) for r in db.tasks(con, p['id'])}
    assert keys == ['parent_mode-1', 'parent_mode-2']
    assert all(rows[key].get('mode') == 'fast' for key in keys), 'Children must inherit the parent mode'
    assert rows['parent_mode']['state'] == 'cancelled'
    assert all(rows[key]['parent'] == 'parent_mode' for key in keys)
    assert db.loads(rows[keys[-1]]['accept']) == [original]
    assert asker.calls[0][0] == 'swarm/smart'
    assert not [c for c in asker.calls if c[1] == review.SYSTEM]
