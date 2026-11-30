from jarvis_code import db, orchestrator, packet, planner, project
from jarvis_code.tests.test_planner import env, Asker, cfg_of, plan_text


def test_split_keeps_original_goal_in_storage_and_packet(env):
    con, p = env
    original = '  Общая цель владельца.\nСохранить все ограничения.  '
    acceptance = 'tests/acceptance/test_origin.py'
    project.import_plan(con, p, {'acceptance_files': {acceptance: 'def test_origin():\n    assert False\n'}, 'tasks': [{'key': 'origin', 'title': 'Original', 'goal': original, 'files': ['calc.py'], 'accept': [acceptance]}]})
    cfg = cfg_of(p)
    red_calls = []

    def red_check(plan, wt, config):
        red_calls.append(plan)
        return []

    def divide(parent):
        key = parent['key']
        own = 'tests/acceptance/test_' + key.replace('-', '_') + '_part.py'
        tasks = [{'key': key + '-1', 'title': 'Part', 'goal': 'Узкая цель', 'files': ['calc.py'], 'accept': [own]}, {'key': key + '-2', 'title': 'Finish', 'goal': 'Завершить часть', 'files': ['calc.py'], 'accept': parent['accept'], 'depends': [key + '-1']}]
        asker = Asker([plan_text(tasks, {own: 'def test_part():\n    assert False\n'})])
        planner.split(con, p, parent, cfg, asker=asker, red_check=red_check, log=lambda *_: None)
        return [orchestrator.task_dict(r) for r in db.tasks(con, p['id']) if r['parent'] == key]

    root = orchestrator.task_dict(db.tasks(con, p['id'])[0])
    children = divide(root)
    for child in children:
        assert child.get('parent_goal') == original
        body = packet.build(child, orchestrator.effective(cfg, child), p['path'], [])
        common = body.split('## Общая цель', 1)[1].split('## Цель', 1)[0]
        assert root['key'] in common
        assert original in common
        assert body.index('## Общая цель') < body.index('## Цель')
    grandchildren = divide(children[0])
    for child in grandchildren:
        assert child.get('parent_goal') == original
        body = packet.build(child, orchestrator.effective(cfg, child), p['path'], [])
        assert original in body.split('## Общая цель', 1)[1].split('## Цель', 1)[0]
    assert len(red_calls) >= 2
