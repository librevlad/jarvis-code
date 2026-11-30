import json
from jarvis_code import conf, db, planner, project


def test_kind_validation_and_split_inheritance(tmp_path, monkeypatch):
    (tmp_path / 'calc.py').write_text('x = 1\n', encoding='utf-8')
    original = 'tests/acceptance/test_original.py'
    first = 'tests/acceptance/test_part.py'
    test_text = 'def test_result():\n    assert False\n'
    cfg = conf.default_project_config()
    cfg['planners'] = ['fake/planner']
    def plan(kind):
        return {'acceptance_files': {original: test_text}, 'tasks': [{'key': 'sample', 'goal': 'goal', 'files': ['calc.py'], 'accept': [original], 'kind': kind}]}
    problems = planner.validate(plan('invalid-kind'), str(tmp_path), cfg, set(), red_check=lambda *a: [])
    assert problems and any('kind' in str(p) for p in problems), 'validate должен отклонять неизвестный kind'
    for bad in ('', None, 12, [], {}):
        assert planner.validate(plan(bad), str(tmp_path), cfg, set(), red_check=lambda *a: [])
    for good in ('feature', 'fix', 'refactor', 'test', 'docs', 'chore'):
        assert planner.validate(plan(good), str(tmp_path), cfg, set(), red_check=lambda *a: []) == []
    default = plan('feature')
    del default['tasks'][0]['kind']
    assert planner.validate(default, str(tmp_path), cfg, set(), red_check=lambda *a: []) == []
    con = db.connect(str(tmp_path / 'split.db'))
    try:
        con.execute("insert into project(id,name,path,created) values (1,'p',?,'stamp')", (str(tmp_path),))
        p = db.project(con, 'p')
        tid = project.add_task(con, p, 'parent', 'parent', 'goal', files=['calc.py'], accept=[original], kind='fix')
        parent = dict(db.task_row(con, tid))
        for field in ('files', 'accept', 'depends'):
            parent[field] = db.loads(parent[field], [])
        child_plan = {'acceptance_files': {first: test_text}, 'tasks': [{'key': 'parent-1', 'goal': 'first', 'files': ['calc.py'], 'accept': [first]}, {'key': 'parent-2', 'goal': 'last', 'files': ['calc.py'], 'accept': [original], 'depends': ['parent-1'], 'kind': 'docs'}]}
        monkeypatch.setattr(planner.gitops, 'ensure_integration', lambda *a, **k: str(tmp_path))
        monkeypatch.setattr(planner.context, 'build', lambda *a, **k: '')
        monkeypatch.setattr(planner.context, 'read', lambda *a, **k: test_text)
        real_import = project.import_plan
        def import_without_git(c, row, supplied):
            return real_import(c, row, {**supplied, 'acceptance_files': {}})
        monkeypatch.setattr(project, 'import_plan', import_without_git)
        keys = planner.split(con, p, parent, cfg, asker=lambda *a, **k: json.dumps(child_plan), red_check=lambda *a: [], log=lambda *a: None)
        assert keys == ['parent-1', 'parent-2']
        children = {r['key']: r for r in db.tasks(con, 1)}
        assert children['parent-1']['kind'] == 'fix'
        assert children['parent-2']['kind'] == 'docs'
        assert children['parent']['state'] == 'cancelled'
    finally:
        con.close()
