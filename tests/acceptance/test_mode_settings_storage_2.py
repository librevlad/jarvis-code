import sqlite3
from jarvis_code import conf, db, project


def test_mode_storage_and_reopen(tmp_path, monkeypatch):
    monkeypatch.setattr(conf, 'find_pytest_python', lambda: 'python')
    cfg = conf.default_project_config()
    cfg['mode'] = 'fast'
    monkeypatch.setattr(conf, 'load_project_config', lambda *a, **k: cfg)
    path = str(tmp_path / 'legacy.db')
    legacy = sqlite3.connect(path)
    legacy.executescript(db.SCHEMA)
    legacy.execute("insert into project(name,path,created) values ('demo',?,'stamp')", (str(tmp_path),))
    legacy.execute("insert into task(project_id,key,title,goal,budget,state,created,updated) values (1,'old','old','old',9,'ready','stamp','stamp')")
    legacy.commit()
    legacy.close()
    con = db.connect(path)
    try:
        p = db.project(con, 'demo')
        old = dict(db.tasks(con, p['id'])[0])
        assert 'mode' in old and old['mode'] == ''
        assert (old['budget'], old['state'], old['created'], old['updated']) == (9, 'ready', 'stamp', 'stamp')
        project.add_task(con, p, 'inherited', 'title', 'goal')
        project.import_plan(con, p, {'mode': 'deep', 'tasks': [
            {'key': 'fallback'},
            {'key': 'empty', 'mode': ''},
            {'key': 'normal', 'mode': 'normal'},
            {'key': 'unknown', 'mode': 'typo'},
            {'key': 'explicit', 'mode': 'fast', 'budget': 8, 'per_model': 5}
        ]})
        rows = {r['key']: dict(r) for r in db.tasks(con, p['id'])}
        assert (rows['inherited']['budget'], rows['inherited']['per_model']) == (2, 1)
        for key in ('fallback', 'empty'):
            assert rows[key]['mode'] == 'deep'
            assert (rows[key]['budget'], rows[key]['per_model']) == (6, 3)
        for key in ('normal', 'unknown'):
            assert rows[key]['mode'] == 'normal'
            assert (rows[key]['budget'], rows[key]['per_model']) == (conf.DEFAULT_BUDGET, conf.DEFAULT_PER_MODEL)
        assert rows['explicit']['mode'] == 'fast'
        assert (rows['explicit']['budget'], rows['explicit']['per_model']) == (8, 5)
        snapshot = [dict(r) for r in db.tasks(con, p['id'])]
        assert len(snapshot) == 7
    finally:
        con.close()
    for _ in range(2):
        con = db.connect(path)
        try:
            assert [dict(r) for r in db.tasks(con, 1)] == snapshot
        finally:
            con.close()
