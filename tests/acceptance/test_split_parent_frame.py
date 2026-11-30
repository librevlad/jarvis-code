import pytest
from jarvis_code import db, orchestrator, planner, project
from jarvis_code.tests.test_planner import env, Asker, cfg_of, plan_text


def setup_parent(env, files, limits):
    con, p = env
    accept = 'tests/acceptance/test_frame_original.py'
    project.import_plan(con, p, {'acceptance_files': {accept: 'def test_original():\n    assert False\n'}, 'tasks': [{'key': 'frame', 'title': 'Frame', 'goal': 'Keep frame', 'files': files, 'limits': limits, 'accept': [accept]}]})
    parent = orchestrator.task_dict(db.tasks(con, p['id'])[0])
    return con, p, parent


def answer(parent, **overrides):
    own = 'tests/acceptance/test_frame_part.py'
    first = {'key': 'frame-1', 'title': 'Part', 'goal': 'Part', 'files': ['calc.py'], 'accept': [own]}
    first.update(overrides)
    last = {'key': 'frame-2', 'title': 'Finish', 'goal': 'Finish', 'files': ['calc.py'], 'accept': parent['accept'], 'depends': ['frame-1']}
    return plan_text([first, last], {own: 'def test_part():\n    assert False\n'})


def test_split_rejects_file_outside_parent_and_explains_retry(env):
    con, p, parent = setup_parent(env, ['calc.py'], {})
    asker = Asker([answer(parent, files=['escape.py'], new_files=['escape.py']), answer(parent)])
    planner.split(con, p, parent, cfg_of(p), asker=asker, red_check=lambda *a: [], log=lambda *_: None)
    assert len(asker.calls) == 2
    assert 'frame-1: файл escape.py вне рамки исходной задачи' in asker.calls[1][2]
    rows = [orchestrator.task_dict(r) for r in db.tasks(con, p['id']) if r['parent'] == 'frame']
    assert all(r['files'] == ['calc.py'] for r in rows)


@pytest.mark.parametrize('dimension,value', [('files', 3), ('lines', 121)])
def test_split_rejects_limit_above_effective_parent(env, dimension, value):
    con, p, parent = setup_parent(env, ['*.py'], {'files': 2})
    cfg = cfg_of(p, limits={'files': 8, 'lines': 120})
    asker = Asker([answer(parent, limits={dimension: value}), answer(parent, limits={'files': 1})])
    planner.split(con, p, parent, cfg, asker=asker, red_check=lambda *a: [], log=lambda *_: None)
    assert len(asker.calls) == 2
    assert dimension in asker.calls[1][2]
    rows = [orchestrator.task_dict(r) for r in db.tasks(con, p['id']) if r['parent'] == 'frame']
    assert rows[0]['limits'] == {'files': 1, 'lines': 120}
    assert rows[1]['limits'] == {'files': 2, 'lines': 120}


def test_split_inherits_missing_limits_with_parent_glob(env):
    con, p, parent = setup_parent(env, ['*.py'], {'lines': 90})
    cfg = cfg_of(p, limits={'files': 4, 'lines': 400})
    asker = Asker([answer(parent)])
    planner.split(con, p, parent, cfg, asker=asker, red_check=lambda *a: [], log=lambda *_: None)
    assert len(asker.calls) == 1
    rows = [orchestrator.task_dict(r) for r in db.tasks(con, p['id']) if r['parent'] == 'frame']
    assert len(rows) == 2
    assert all(r['limits'] == {'files': 4, 'lines': 90} for r in rows)
