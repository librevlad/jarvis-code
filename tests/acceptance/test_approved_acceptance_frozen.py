from pathlib import Path
import pytest
from jarvis_code import db, gitops, planner, project
from jarvis_code.tests.test_jarvis_code import env, make


def test_import_refuses_replacement_without_partial_writes(env):
    con, tmp = env
    old = 'tests/acceptance/test_frozen.py'
    fresh = 'tests/acceptance/test_fresh.py'
    original = 'def test_frozen():\n    assert False\n'
    task = {'key': 'first', 'goal': 'first', 'files': ['calc.py'], 'accept': [old]}
    p = make(con, tmp, [task], accept={old: original})
    row = db.tasks(con, p['id'])[0]
    db.set_state(con, row['id'], 'accepted')
    integ = Path(project.wt_root(p['name'])) / '_integration'
    before = gitops.head(str(integ))
    replacement = {'tasks': [{**task, 'key': 'second', 'accept': [old, fresh]}], 'acceptance_files': {fresh: 'def test_fresh():\n    assert False\n', old: 'def test_frozen():\n    assert True\n'}}
    with pytest.raises(ValueError) as error:
        project.import_plan(con, p, replacement)
    assert str(error.value) == f'приёмочный тест уже утверждён: {old} — новый тест кладите в новый файл'
    assert (integ / old).read_text(encoding='utf-8') == original
    assert not (integ / fresh).exists()
    assert gitops.head(str(integ)) == before
    assert len(db.tasks(con, p['id'])) == 1
    assert gitops.porcelain(str(integ)) == ''
    replacement['acceptance_files'] = {old: original}
    replacement['tasks'][0]['accept'] = [old]
    project.import_plan(con, p, replacement)
    assert len(db.tasks(con, p['id'])) == 2
    assert gitops.head(str(integ)) == before


def test_validate_reports_approved_file_conflict(tmp_path):
    rel = 'tests/acceptance/test_frozen.py'
    target = tmp_path / rel
    target.parent.mkdir(parents=True)
    original = 'def test_frozen():\n    assert False\n'
    target.write_text(original, encoding='utf-8')
    (tmp_path / 'calc.py').write_text('value = 0\n', encoding='utf-8')
    plan = {'tasks': [{'key': 'change', 'goal': 'change', 'files': ['calc.py'], 'accept': [rel]}], 'acceptance_files': {rel: 'def test_frozen():\n    assert True\n'}}
    problems = planner.validate(plan, str(tmp_path), {'protected': []}, set(), red_check=lambda *a: [])
    assert f'приёмочный тест уже утверждён: {rel} — новый тест кладите в новый файл' in '\n'.join(problems)
    assert target.read_text(encoding='utf-8') == original
    plan['acceptance_files'][rel] = original
    assert planner.validate(plan, str(tmp_path), {'protected': []}, set(), red_check=lambda *a: []) == []
