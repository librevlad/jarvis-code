import re
import sys

import pytest

from jarvis_code import __main__ as cli
from jarvis_code import gates, orchestrator, planner
from jarvis_code.tests.test_jarvis_code import env, make, ADD, Fake, GOOD_ADD


@pytest.mark.parametrize('command', ['run', 'do'])
def test_attempt_is_visible_before_executor_finishes(env, monkeypatch, tmp_path, command):
    con, root = env
    make(con, root, [ADD])
    logfile = tmp_path / 'run.log'
    snapshots = []
    fake = Fake({'calc.py': GOOD_ADD})
    real_run = orchestrator.run
    monkeypatch.setattr(gates, 'g1', lambda *a, **k: ([], ''))
    monkeypatch.setattr(gates, 'g2', lambda *a, **k: ([], 'ok'))

    def executor(*args, **kwargs):
        snapshots.append((logfile.read_text(encoding='utf-8'), sys.stdout.line_buffering))
        return fake(*args, **kwargs)

    def run(*args, **kwargs):
        return real_run(*args, executor=executor, **kwargs)

    monkeypatch.setattr(orchestrator, 'run', run)
    monkeypatch.setattr(planner, 'make', lambda *a, **k: {'id': 'draft'})
    monkeypatch.setattr(planner, 'summary_md', lambda *a: 'draft ready')
    monkeypatch.setattr(planner, 'approve', lambda *a, **k: {})
    argv = ['run', 'demo', '--log', str(logfile)] if command == 'run' else ['do', 'demo', 'request', '--yes', '--log', str(logfile)]
    stdout, stderr = sys.stdout, sys.stderr
    stream = None
    try:
        rc = cli.main(argv)
        stream = sys.stdout
    finally:
        if sys.stdout is not stdout:
            stream = sys.stdout
        sys.stdout, sys.stderr = stdout, stderr
        if stream is not None and stream is not stdout:
            stream.close()
    assert rc == 0
    assert snapshots
    text, line_buffered = snapshots[0]
    assert line_buffered, 'Файл журнала должен быть открыт с buffering=1'
    lines = [line for line in text.splitlines() if 'add:' in line]
    assert lines, 'Строка начала попытки должна читаться из executor до завершения run'
    assert all(re.match(r'^\[\d{2}:\d{2}:\d{2}\] ', line) for line in lines)
