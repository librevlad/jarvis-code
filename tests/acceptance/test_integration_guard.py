import os
import time
from pathlib import Path

import pytest

from jarvis_code import conf, db, gates, gitops, orchestrator, planner, procs, project
from jarvis_code.tests.test_jarvis_code import env, make, ADD, MUL, ACCEPT, Fake, GOOD_ADD


def fake_clock(monkeypatch):
    elapsed = [0.0]
    monkeypatch.setattr(time, 'monotonic', lambda: elapsed[0])
    def advance(seconds):
        assert seconds > 0
        elapsed[0] += seconds
        assert elapsed[0] <= 121, 'Ожидание вышло за предел 120 секунд'
    monkeypatch.setattr(time, 'sleep', advance)
    return elapsed


def lockfile(p):
    return Path(conf.LOCK_DIR) / (p['name'] + '.integ.lock')


@pytest.mark.parametrize('operation', ['import', 'make', 'split', 'recover'])
def test_live_holder_blocks_before_any_integration_mutation(env, monkeypatch, operation):
    con, root = env
    p = make(con, root, [ADD])
    path = lockfile(p)
    path.parent.mkdir(parents=True, exist_ok=True)
    pid = os.getpid() + 100000
    path.write_text(str(pid), encoding='utf-8')
    monkeypatch.setattr(procs, 'pid_alive', lambda value: value == pid)
    elapsed = fake_clock(monkeypatch)
    touched = []
    original = gitops.ensure_integration
    def ensure(*args, **kwargs):
        touched.append(True)
        return original(*args, **kwargs)
    monkeypatch.setattr(gitops, 'ensure_integration', ensure)
    def asker(*args, **kwargs):
        pytest.fail('Модель вызвана до получения замка интеграции')
    cfg = conf.load_project_config(p['path'], p['name'])
    with pytest.raises(orchestrator.Locked):
        if operation == 'import':
            project.import_plan(con, p, {'tasks': [MUL], 'acceptance_files': {MUL['accept'][0]: ACCEPT[MUL['accept'][0]]}})
        elif operation == 'make':
            planner.make(con, p, 'request', cfg, asker=asker, log=lambda *a: None)
        elif operation == 'split':
            task = orchestrator.task_dict(db.tasks(con, p['id'])[0])
            planner.split(con, p, task, cfg, asker=asker, log=lambda *a: None)
        else:
            orchestrator.recover(con, p, log=lambda *a: None)
    assert 120 <= elapsed[0] <= 121
    assert touched == []
    assert path.read_text(encoding='utf-8') == str(pid)
    assert [t['key'] for t in db.tasks(con, p['id'])] == ['add']


def test_dead_holder_is_replaced_and_import_commit_is_guarded(env, monkeypatch):
    con, root = env
    p = make(con, root, [ADD])
    path = lockfile(p)
    path.parent.mkdir(parents=True, exist_ok=True)
    dead = os.getpid() + 100000
    path.write_text(str(dead), encoding='utf-8')
    monkeypatch.setattr(procs, 'pid_alive', lambda pid: pid != dead)
    original = gitops.commit_all
    commits = []
    def commit(wt, message):
        assert path.read_text(encoding='utf-8').strip() == str(os.getpid())
        commits.append(wt)
        return original(wt, message)
    monkeypatch.setattr(gitops, 'commit_all', commit)
    ids = project.import_plan(con, p, {'tasks': [MUL], 'acceptance_files': {MUL['accept'][0]: ACCEPT[MUL['accept'][0]]}})
    assert len(ids) == 1 and len(commits) == 1
    assert not path.exists()


def test_release_while_waiting_allows_import(env, monkeypatch):
    con, root = env
    p = make(con, root, [ADD])
    path = lockfile(p)
    path.parent.mkdir(parents=True, exist_ok=True)
    pid = os.getpid() + 100000
    path.write_text(str(pid), encoding='utf-8')
    monkeypatch.setattr(procs, 'pid_alive', lambda value: value == pid)
    elapsed = [0.0]
    monkeypatch.setattr(time, 'monotonic', lambda: elapsed[0])
    def release(seconds):
        elapsed[0] += seconds
        path.unlink()
    monkeypatch.setattr(time, 'sleep', release)
    ids = project.import_plan(con, p, {'tasks': [MUL], 'acceptance_files': {MUL['accept'][0]: ACCEPT[MUL['accept'][0]]}})
    assert elapsed[0] > 0, 'Импорт обязан дождаться освобождения живого владельца'
    assert len(ids) == 1
    assert not path.exists()


def test_merge_postcheck_and_revert_share_one_guard(env, monkeypatch):
    con, root = env
    p = make(con, root, [ADD])
    path = lockfile(p)
    integ = Path(project.wt_root(p['name'])) / '_integration'
    cfg = conf.load_project_config(p['path'], p['name'])
    cfg['review'] = 'off'
    fake = Fake({'calc.py': GOOD_ADD})
    phases = []
    monkeypatch.setattr(gates, 'g0', lambda *a, **k: [])
    monkeypatch.setattr(gates, 'g1', lambda *a, **k: ([], ''))
    def held():
        assert path.exists(), 'Операция интеграции выполняется без замка'
        assert path.read_text(encoding='utf-8').strip() == str(os.getpid())
    def executor(*args, **kwargs):
        assert not path.exists(), 'Нельзя держать интеграцию на время работы модели'
        gitops.git(['commit', '--allow-empty', '-m', 'concurrent integration progress'], str(integ))
        return fake(*args, **kwargs)
    real_merge, real_revert = gitops.merge, gitops.revert_last_merge
    def merge(*args, **kwargs):
        held()
        phases.append('merge')
        return real_merge(*args, **kwargs)
    def g2(task, cfg, wt, **kwargs):
        if Path(wt) == integ:
            held()
            phases.append('postcheck')
            return ['post-merge failure'], 'failed'
        return [], 'ok'
    def revert(*args, **kwargs):
        held()
        phases.append('revert')
        return real_revert(*args, **kwargs)
    monkeypatch.setattr(gitops, 'merge', merge)
    monkeypatch.setattr(gitops, 'revert_last_merge', revert)
    monkeypatch.setattr(gates, 'g2', g2)
    task = db.tasks(con, p['id'])[0]
    result = orchestrator.attempt(con, p, cfg, task, executor=executor, log=lambda *a: None)
    assert result == 'reverted'
    assert phases == ['merge', 'postcheck', 'revert']
    assert not path.exists()
