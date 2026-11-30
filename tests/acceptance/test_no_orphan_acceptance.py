from jarvis_code import planner


def test_orphan_is_rejected_before_red_check(tmp_path):
    (tmp_path / 'calc.py').write_text('value = 0\n', encoding='utf-8')
    used = 'tests/acceptance/test_used.py'
    orphan = 'tests/acceptance/test_orphan.py'
    plan = {'tasks': [{'key': 'change', 'goal': 'change calc', 'files': ['calc.py'], 'accept': [used]}], 'acceptance_files': {used: 'def test_used():\n    assert False\n', orphan: 'def test_orphan():\n    assert False\n'}}
    calls = []
    def red_check(*args):
        calls.append(args)
        return []
    problems = planner.validate(plan, str(tmp_path), {'protected': []}, set(), red_check=red_check)
    assert problems and orphan in '\n'.join(problems)
    assert calls == []
    del plan['acceptance_files'][orphan]
    assert planner.validate(plan, str(tmp_path), {'protected': []}, set(), red_check=red_check) == []
    assert len(calls) == 1
