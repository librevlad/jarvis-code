from jarvis_code import db, orchestrator, planner, project
from jarvis_code.tests.test_planner import env, Asker, cfg_of, plan_text


def test_split_preserves_contract_acceptance_and_no_recursive_run(env, monkeypatch):
    con, p = env
    original = 'tests/acceptance/test_contract_original.py'
    own = 'tests/acceptance/test_contract_part.py'
    original_text = 'def test_original():\n    assert False\n'
    project.import_plan(con, p, {'acceptance_files': {original: original_text}, 'tasks': [{'key': 'contract', 'title': 'Contract', 'goal': 'Owner goal', 'files': ['calc.py'], 'accept': [original], 'critical': True, 'models': ['owner/model'], 'budget': 7, 'per_model': 3, 'allow_deps': False}]})
    parent = orchestrator.task_dict(db.tasks(con, p['id'])[0])
    tasks = [{'key': 'contract-1', 'title': 'Part', 'goal': 'Part', 'files': ['calc.py'], 'accept': [own], 'critical': False, 'models': ['unwanted/model'], 'budget': 99, 'per_model': 88, 'allow_deps': True}, {'key': 'contract-2', 'title': 'Finish', 'goal': 'Finish', 'files': ['calc.py'], 'accept': [original], 'depends': ['contract-1']}]
    asker = Asker([plan_text(tasks, {own: 'def test_part():\n    assert False\n'})])
    red_calls = []

    def red_check(*args):
        red_calls.append(args)
        return []

    planner.split(con, p, parent, cfg_of(p), asker=asker, red_check=red_check, log=lambda *_: None)
    children = [orchestrator.task_dict(r) for r in db.tasks(con, p['id']) if r['parent'] == 'contract']
    assert children[-1]['accept'] == parent['accept']
    calls_before = len(asker.calls)

    def fail_attempt(con, prow, cfg, task, *args):
        db.set_state(con, task['id'], 'needs_owner', 'deterministic exhausted task')

    monkeypatch.setattr(orchestrator, 'attempt', fail_attempt)
    orchestrator.run(con, p['name'], executor=lambda *a, **k: None, planner_asker=asker, red_check=red_check, max_tasks=1, log=lambda *_: None)
    assert len(asker.calls) == calls_before
    assert len(db.tasks(con, p['id'])) == 3
    assert db.task_row(con, children[0]['id'])['state'] == 'needs_owner'
    assert db.task_row(con, children[0]['id'])['replans'] == 0
    assert red_calls
    for child in children:
        assert bool(child['critical']) is True
        assert child['models'] == parent['models']
        assert child['budget'] == parent['budget']
        assert child['per_model'] == parent['per_model']
        assert bool(child['allow_deps']) == bool(parent['allow_deps'])
        assert orchestrator.effective(cfg_of(p), child)['review'] == 'required'
