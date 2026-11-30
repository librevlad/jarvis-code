from pathlib import Path

from jarvis_code import conf, db, gates, gitops, orchestrator
from jarvis_code.tests.test_jarvis_code import env, make, Fake, ADD, GOOD_ADD


def inspect_source(root, source, path='app.py', previous=None):
    root.mkdir()
    wt = str(root)
    gitops.git(['init', '-q', '-b', 'main'], wt)
    p = root / path
    p.parent.mkdir(parents=True, exist_ok=True)
    if previous is not None:
        p.write_bytes(previous.encode('utf-8'))
    gitops.git(['add', '-A'], wt)
    gitops.git(['commit', '-q', '--allow-empty', '-m', 'base'], wt)
    base = gitops.head(wt)
    p.write_bytes(source.encode('utf-8'))
    gitops.git(['add', '-A'], wt)
    gitops.git(['commit', '-q', '-m', 'change'], wt)
    return gates.g0({'files': [path]}, {'limits': {'files': 8, 'lines': 400}}, gitops.changes(wt, base), '', '')


def test_module_patch_contract(tmp_path):
    bad = [
        ('import argparse\nargparse.ArgumentParser.parse_args = lambda self: None\n', 2),
        ('import json as j\nj.dumps = str\n', 2),
        ('from argparse import ArgumentParser as Parser\nParser.parse_args = lambda self: None\n', 2),
        ('import sys as s\ns.modules["fake"] = object()\n', 2),
        ('from sys import modules as registry\nregistry["fake"] = object()\n', 2),
        ('import json\nsetattr(json, "dumps", str)\n', 2),
        ('import argparse as ap\nsetattr(ap.ArgumentParser, "parse_args", lambda self: None)\n', 2),
        ('import json\nif True:\n    json.dumps = str\n', 3),
        ('try:\n    import json as j\n    j.dumps = str\nexcept Exception:\n    pass\n', 3),
        ('import json\njson.dumps: object = str\n', 2),
        ('import json\njson.extra += 1\n', 2),
        ('import json\nlocal, json.dumps = (str, str)\n', 2),
    ]
    for i, (source, line) in enumerate(bad):
        for modified in (False, True):
            previous = source.splitlines()[0] + '\n' if modified else None
            problems = inspect_source(tmp_path / ('bad%d_%s' % (i, modified)), source, previous=previous)
            assert 'подмена модуля при импорте: app.py:' + str(line) in problems
    good = [
        ('app.py', 'import json\ndumps = json.dumps\nvalue = 1\n'),
        ('app.py', 'class Local:\n    pass\nLocal.value = 1\nsetattr(Local, "other", 2)\n'),
        ('app.py', 'import json\ndef patch():\n    json.dumps = str\n'),
        ('app.py', 'import json\nasync def patch():\n    setattr(json, "dumps", str)\n'),
        ('app.py', 'import json\nclass Local:\n    json.dumps = str\n'),
        ('app.py', 'import json\npatch = lambda: setattr(json, "dumps", str)\n'),
        ('app.py', 'import json\ndef broken(\n'),
        ('tests/helper.py', bad[0][0]),
        ('pkg/tests/helper.py', bad[0][0]),
        ('notes.txt', bad[0][0]),
    ]
    for i, (path, source) in enumerate(good):
        assert inspect_source(tmp_path / ('good' + str(i)), source, path) == []
    problems = inspect_source(tmp_path / 'not-tests', bad[1][0], 'tests_support/app.py')
    assert 'подмена модуля при импорте: tests_support/app.py:2' in problems


def test_executor_patch_rejected_before_build(env, monkeypatch):
    con, tmp = env
    p = make(con, tmp, [dict(ADD, files=['calc.py', 'patcher.py'], budget=1)])
    calls = []
    monkeypatch.setattr(gates, 'g1', lambda *a, **k: (calls.append('build') or [], ''))
    payload = 'import argparse\nargparse.ArgumentParser.parse_args = lambda self: None\n'
    orchestrator.run(con, 'demo', executor=Fake({'calc.py': GOOD_ADD, 'patcher.py': payload}), log=lambda *_: None)
    task = db.tasks(con, p['id'])[0]
    attempt = db.attempts(con, task['id'])[0]
    assert attempt['outcome'] == 'rejected'
    assert 'подмена модуля при импорте: patcher.py:2' in attempt['feedback']
    assert task['state'] == 'needs_owner'
    assert calls == []
    integ = str(Path(conf.WT_DIR) / 'demo' / '_integration')
    assert 'patcher.py' not in gitops.git(['ls-tree', '-r', '--name-only', 'HEAD'], integ).splitlines()
    assert not (Path(p['path']) / 'patcher.py').exists()
