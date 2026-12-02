from copy import deepcopy

from jarvis_code import db, orchestrator, planner, project
from jarvis_code.tests.test_planner import env, Asker, cfg_of, plan_text


def test_split_normalizes_execution_settings_before_red_and_import(env):
    con, p = env
    cfg = cfg_of(p)
    cfg['models'] = ['project/model']
    cases = [
        (['owner/model'], False, {'models': ['unwanted/model'], 'budget': 99, 'per_model': 88, 'allow_deps': True}),
        (['owner/model'], True, {'models': ['unwanted/model'], 'budget': 99, 'per_model': 88, 'allow_deps': False}),
        (['owner/model'], True, {}),
        ([], False, {'models': ['unwanted/model'], 'budget': 99, 'per_model': 88, 'allow_deps': True}),
        ([], True, {'models': 42, 'budget': 'invalid', 'per_model': {}, 'allow_deps': False}),
    ]
    fields = ('models', 'budget', 'per_model', 'allow_deps')
    for index, (models, allow_deps, supplied) in enumerate(cases):
        key = 'settings' + str(index)
        original = 'tests/acceptance/test_' + key + '_original.py'
        own = 'tests/acceptance/test_' + key + '_part.py'
        project.import_plan(con, p, {
            'acceptance_files': {original: 'def test_original():\n    assert False\n'},
            'tasks': [{'key': key, 'title': key, 'goal': 'Owner goal', 'files': ['calc.py'], 'accept': [original], 'models': models, 'budget': 7, 'per_model': 3, 'allow_deps': allow_deps}],
        })
        parent = orchestrator.task_dict(next(r for r in db.tasks(con, p['id']) if r['key'] == key))
        parts = [
            dict({'key': key + '-1', 'title': 'Part', 'goal': 'Part', 'files': ['calc.py'], 'accept': [own]}, **supplied),
            dict({'key': key + '-2', 'title': 'Finish', 'goal': 'Finish', 'files': ['calc.py'], 'accept': [original], 'depends': [key + '-1']}, **supplied),
        ]
        seen = []

        def red_check(plan, wt, checked_cfg):
            seen.append(deepcopy(plan))
            return []

        asker = Asker([plan_text(parts, {own: 'def test_part():\n    assert False\n'})])
        try:
            planner.split(con, p, parent, cfg, asker=asker, red_check=red_check, log=lambda *_: None)
        except planner.PlanError as exc:
            assert False, f'Valid split must ignore model execution settings in case {index}: {exc}'
        assert seen, 'The normalized plan must reach red_check'
        for checked_plan in seen:
            for child in checked_plan['tasks']:
                for field in fields:
                    assert child.get(field) == parent[field], (index, 'red_check', field, child.get(field), parent[field])
        children = [orchestrator.task_dict(r) for r in db.tasks(con, p['id']) if r['parent'] == key]
        assert len(children) == 2
        for child in children:
            for field in fields:
                assert child[field] == parent[field], (index, 'stored', field, child[field], parent[field])
            assert orchestrator.effective(cfg, child)['models'] == (models or ['project/model'])
