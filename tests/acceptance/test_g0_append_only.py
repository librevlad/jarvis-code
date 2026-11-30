import json
from pathlib import Path

from jarvis_code import conf, db, gates, gitops, orchestrator
from jarvis_code.tests.test_jarvis_code import env, make, Fake, ADD, GOOD_ADD


def check_change(root, before, after, patterns):
    root.mkdir()
    wt = str(root)
    gitops.git(['init', '-q', '-b', 'main'], wt)
    gitops.git(['config', 'core.quotePath', 'false'], wt)
    for name, text in before.items():
        p = root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(text.encode('utf-8'))
    gitops.git(['add', '-A'], wt)
    gitops.git(['commit', '-q', '--allow-empty', '-m', 'base'], wt)
    base = gitops.head(wt)
    for name, text in after.items():
        p = root / name
        if text is None:
            p.unlink()
        else:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(text.encode('utf-8'))
    gitops.git(['add', '-A'], wt)
    gitops.git(['commit', '-q', '--allow-empty', '-m', 'change'], wt)
    names = sorted(set(before) | set(after))
    cfg = {'append_only': patterns, 'limits': {'files': 8, 'lines': 400}}
    return gates.g0({'files': names}, cfg, gitops.changes(wt, base), '', '')


def test_append_only_contract(tmp_path):
    expected = ['**/HANDOFF.md', '**/*.jsonl', '**/Отчёты*.md', 'docs/journal/**']
    cases = [
        ('notes/HANDOFF.md', 'one\ntwo\n', 'changed\ntwo\n'),
        ('logs/events.jsonl', '{}\n{}\n', '{}\n'),
        ('notes/Отчёты недели.md', 'one\ntwo\n', 'two\none\n'),
        ('docs/journal/day.txt', 'one\ntwo\n', 'one\ninserted\ntwo\n'),
        ('docs/journal/deleted.md', 'one\n', None),
        ('docs/journal/empty.md', '', None),
        ('docs/journal/partial.md', 'one', 'one-more\n'),
        ('docs/journal/newline.md', 'one', 'one\ntwo\n'),
        ('docs/journal/crlf.md', 'one\r\n', 'one\nnext\n'),
    ]
    for i, (name, old, new) in enumerate(cases):
        problems = check_change(tmp_path / ('bad' + str(i)), {name: old}, {name: new}, expected)
        assert 'журнал переписан задним числом: ' + name in problems
    assert conf.default_project_config().get('append_only') == expected
    allowed = [
        ({'docs/journal/a.md': 'one\n'}, {'docs/journal/a.md': 'one\ntwo\n'}),
        ({'docs/journal/a.md': ''}, {'docs/journal/a.md': 'first\n'}),
        ({}, {'docs/journal/new.md': 'first\n'}),
        ({'ordinary.md': 'old\n'}, {'ordinary.md': 'new\n'}),
        ({'docs/journal/a.md': 'same\n'}, {'docs/journal/a.md': 'same\n', 'ordinary.md': 'new\n'}),
    ]
    for i, (before, after) in enumerate(allowed):
        assert check_change(tmp_path / ('good' + str(i)), before, after, expected) == []
    custom = 'notes/history.txt'
    assert 'журнал переписан задним числом: ' + custom in check_change(tmp_path / 'custom', {custom: 'old\n'}, {custom: 'new\n'}, ['notes/*.txt'])
    assert check_change(tmp_path / 'disabled', {'docs/journal/a.md': 'old\n'}, {'docs/journal/a.md': 'new\n'}, []) == []
    old = 'docs/journal/old.md'
    problems = check_change(tmp_path / 'rename', {old: 'history\n'}, {old: None, 'archive.md': 'history\n'}, expected)
    assert 'журнал переписан задним числом: ' + old in problems


def test_executor_rewrite_rejected_before_build(env, monkeypatch):
    con, tmp = env
    name = 'docs/journal/history.md'
    p = make(con, tmp, [dict(ADD, files=['calc.py', name], budget=1)])
    journal = Path(p['path']) / name
    journal.parent.mkdir(parents=True, exist_ok=True)
    journal.write_bytes(b'old\n')
    gitops.commit_all(p['path'], 'seed journal')
    calls = []
    monkeypatch.setattr(gates, 'g1', lambda *a, **k: (calls.append('build') or [], ''))
    orchestrator.run(con, 'demo', executor=Fake({'calc.py': GOOD_ADD, name: 'rewritten\n'}), log=lambda *_: None)
    task = db.tasks(con, p['id'])[0]
    attempt = db.attempts(con, task['id'])[0]
    assert attempt['outcome'] == 'rejected'
    assert 'журнал переписан задним числом: ' + name in attempt['feedback']
    assert task['state'] == 'needs_owner'
    assert calls == []
    assert journal.read_bytes() == b'old\n'
    integ = str(Path(conf.WT_DIR) / 'demo' / '_integration')
    assert gitops.git(['show', 'HEAD:' + name], integ) == 'old\n'
