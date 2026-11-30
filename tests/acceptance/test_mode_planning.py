import pytest
from jarvis_code import conf, db, planner, review
from jarvis_code.tests.test_planner import env, Asker, cfg_of, plan_text


def test_modes_control_planning_and_freeze_draft(env, monkeypatch):
    con, p = env
    task = {'key': 'changed_add', 'title': 'change add', 'goal': 'Return 6 for add(2, 3)', 'files': ['calc.py'], 'accept': ['tests/acceptance/test_changed_add.py']}
    source = 'from calc import add\n\ndef test_changed_add():\n    assert add(2, 3) == 6\n'
    good = plan_text([task], {task['accept'][0]: source})
    fast_cfg = cfg_of(p, mode='fast')
    asker = Asker([good])
    # Exercise the real make: an explicit request mode overrides a different project mode.
    project_cfg = cfg_of(p, mode='normal')
    draft = planner.make(con, p, 'change add', project_cfg, mode='fast', asker=asker, log=lambda *_: None)
    assert project_cfg['mode'] == 'normal'
    assert not [c for c in asker.calls if c[1] == review.SYSTEM], 'FAST must not call a critic'
    assert draft.get('mode') == 'fast'
    planning_calls = [c for c in asker.calls if c[1] == planner.SYSTEM]
    assert planning_calls
    assert planning_calls[0][0] == 'swarm/smart'
    assert all(c[0] in ['swarm/smart', 'opencode/big-pickle'] for c in planning_calls)
    assert 'fast' in planner.summary_md(draft).lower()
    assert not db.tasks(con, p['id'])
    loaded = next(d for d in planner.drafts(p['name']) if d['id'] == draft['id'])
    assert loaded['mode'] == 'fast'
    original_load = conf.load_project_config
    monkeypatch.setattr(conf, 'load_project_config', lambda *a, **k: dict(original_load(*a, **k), mode='deep'))
    planner.approve(con, p, draft['id'])
    row = dict(db.tasks(con, p['id'])[0])
    assert row['mode'] == 'fast'
    assert (row['budget'], row['per_model']) == (2, 1)
    before = {d['id'] for d in planner.drafts(p['name'])}
    next_task = dict(task, key='deep_add')
    deep_good = plan_text([next_task], {task['accept'][0]: source})
    with pytest.raises(planner.PlanError, match='режим DEEP: критик не ответил'):
        planner.make(con, p, 'deep change', cfg_of(p, mode='deep'), asker=Asker([deep_good], fail={'cr/x'}), log=lambda *_: None)
    assert {d['id'] for d in planner.drafts(p['name'])} == before
    malformed = Asker(['not json'])
    with pytest.raises(planner.PlanError):
        planner.make(con, p, 'invalid', fast_cfg, asker=malformed, log=lambda *_: None)
    planning_calls = [c for c in malformed.calls if c[1] == planner.SYSTEM]
    assert {c[0] for c in planning_calls} == {'swarm/smart', 'opencode/big-pickle'}
    assert all(sum(c[0] == model for c in planning_calls) <= 3 for model in {c[0] for c in planning_calls})
    green = source.replace('== 6', '== 5')
    with pytest.raises(planner.PlanError):
        planner.make(con, p, 'green tests forbidden', fast_cfg, asker=Asker([plan_text([dict(task, key='green_add')], {task['accept'][0]: green})]), log=lambda *_: None)
