import copy
import sqlite3
from jarvis_code import conf, db, orchestrator, project


def test_mode_settings_and_storage(tmp_path, monkeypatch):
    monkeypatch.setattr(conf, 'find_pytest_python', lambda: 'python')
    monkeypatch.setattr(conf, 'PROFILE', str(tmp_path / 'profile'))
    cfg = conf.default_project_config()
    cfg.update(mode='normal', review='best_effort')
    cfg['timeouts']['test'] = 71
    cfg['timeouts']['review'] = 72
    before = copy.deepcopy(cfg)
    fast = orchestrator.effective(cfg, {'mode': 'fast'})
    assert fast['review'] == 'off', 'FAST must disable optional review'
    assert fast['planners'] == ['swarm/smart', 'opencode/big-pickle']
    assert (fast['budget'], fast['per_model']) == (2, 1)
    assert fast['timeouts']['executor'] == 900
    assert fast['timeouts']['plan'] == 300
    assert fast['timeouts']['plan_total'] == 600
    assert fast['timeouts']['test'] == 71
    assert fast['timeouts']['review'] == 72
    deep = orchestrator.effective(cfg, {'mode': 'deep'})
    assert deep['review'] == 'required'
    assert (deep['budget'], deep['per_model']) == (6, 3)
    assert deep['timeouts']['executor'] == 2400
    normal = orchestrator.effective(cfg, {'mode': 'normal'})
    unknown = orchestrator.effective(cfg, {'mode': 'not-a-mode'})
    for key in ('models', 'limits', 'timeouts', 'review', 'protected', 'test', 'build'):
        assert normal[key] == cfg[key]
        assert unknown[key] == cfg[key]
    inherited = orchestrator.effective(dict(cfg, mode='deep'), {'mode': ''})
    assert inherited['timeouts']['executor'] == 2400
    overridden = orchestrator.effective(cfg, {'mode': 'fast', 'critical': True, 'models': ['custom/model'], 'limits': {'lines': 99}})
    assert overridden['review'] == 'required'
    assert overridden['models'] == ['custom/model']
    assert overridden['limits']['lines'] == 99
    assert overridden['limits']['files'] == cfg['limits']['files']
    assert cfg == before
    fast['timeouts']['test'] = 999
    assert cfg == before
    assert conf.DEFAULT_MODE == 'normal'
    assert set(conf.MODES) == {'fast', 'normal', 'deep'}
    path = tmp_path / 'old.db'
    legacy = sqlite3.connect(str(path))
    legacy.executescript(db.SCHEMA)
    legacy.execute("insert into project(name,path,created) values ('demo',?,'stamp')", (str(tmp_path),))
    legacy.execute("insert into task(project_id,key,title,goal,state,created,updated) values (1,'old','old','old','ready','stamp','stamp')")
    legacy.commit()
    legacy.close()
    con = db.connect(str(path))
    try:
        p = db.project(con, 'demo')
        old = dict(db.tasks(con, p['id'])[0])
        assert 'mode' in old and not old['mode']
        assert old['key'] == 'old' and old['state'] == 'ready'
        monkeypatch.setattr(conf, 'load_project_config', lambda *a, **k: dict(cfg, mode='fast'))
        project.add_task(con, p, 'inherited', 'title', 'goal')
        project.import_plan(con, p, {'tasks': [
            {'key': 'deep', 'mode': 'deep'},
            {'key': 'explicit', 'mode': 'deep', 'budget': 8, 'per_model': 5},
            {'key': 'normal', 'mode': 'normal'},
            {'key': 'unknown', 'mode': 'typo'}]})
        rows = {r['key']: dict(r) for r in db.tasks(con, p['id'])}
        assert (rows['inherited']['budget'], rows['inherited']['per_model']) == (2, 1)
        assert rows['deep']['mode'] == 'deep'
        assert (rows['deep']['budget'], rows['deep']['per_model']) == (6, 3)
        assert (rows['explicit']['budget'], rows['explicit']['per_model']) == (8, 5)
        for key in ('normal', 'unknown'):
            assert (rows[key]['budget'], rows[key]['per_model']) == (conf.DEFAULT_BUDGET, conf.DEFAULT_PER_MODEL)
    finally:
        con.close()
    con = db.connect(str(path))
    try:
        assert len(db.tasks(con, 1)) == 5
        assert dict(db.tasks(con, 1)[0])['key'] == 'old'
    finally:
        con.close()
