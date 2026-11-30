import json
import pytest
from jarvis_code import db, orchestrator, project
from jarvis_code.tests.test_jarvis_code import env, make

@pytest.mark.parametrize('other_state', ['cancelled', 'ready'])
def test_current_accept_is_never_pending(env, other_state):
    con, tmp = env
    shared = 'tests/acceptance/test_shared.py'
    future = 'tests/acceptance/test_future.py'
    tasks = [
        {'key': 'parent', 'goal': 'parent', 'files': ['calc.py'], 'accept': [shared, future]},
        {'key': 'child', 'goal': 'child', 'files': ['calc.py'], 'accept': [shared]},
    ]
    p = make(con, tmp, tasks, accept={shared: 'def test_shared():\n    assert False\n', future: 'def test_future():\n    assert False\n'})
    parent, child = db.tasks(con, p['id'])
    db.set_state(con, parent['id'], other_state)
    pending = orchestrator.pending_tests(con, p, 'child')
    assert shared not in pending
    assert future in pending
    assert not set(json.loads(child['accept'])) & set(pending)
