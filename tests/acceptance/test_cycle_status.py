import builtins
import contextlib
import io
import json
from pathlib import Path

from jarvis_code import __main__ as cli
from jarvis_code import conf, control, db, mcp_server, navigator, planner, runner


def test_cycle_status_public_contract_and_read_only(tmp_path, monkeypatch):
    profile = tmp_path / 'profile'
    for key, value in [('PROFILE', profile), ('DB_PATH', profile / 'status.db'), ('LOCK_DIR', profile / 'locks'), ('WT_DIR', profile / 'wt')]:
        monkeypatch.setattr(conf, key, str(value))
    monkeypatch.setattr(conf, 'load_project_config', lambda *a, **k: {'merge': 'owner'})
    monkeypatch.setattr(mcp_server, 'running', lambda *a: 0)
    monkeypatch.setattr(planner, 'drafts', lambda *a: [])
    con = db.connect()
    for name in ('alpha', 'beta', 'absent'):
        con.execute('insert into project(name,path,created) values (?,?,?)', (name, str(tmp_path / name), '2026-01-01'))
    con.close()

    def forbidden(*args, **kwargs):
        raise AssertionError('status attempted a state change or model call')

    for module, names in [(control, ('save', 'tick', 'step', 'lead')), (planner, ('ask', 'ask_codex', 'ask_opencode')), (navigator, ('ask',)), (runner, ('opencode', 'prepare', 'ensure_service'))]:
        for name in names:
            monkeypatch.setattr(module, name, forbidden)

    def cli_text(name=None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            assert cli.main(['status'] + ([name] if name else [])) == 0
        assert err.getvalue() == ''
        return out.getvalue()

    def mcp_text(name):
        con = db.connect()
        try:
            return mcp_server.status_text(con, db.project(con, name))
        finally:
            con.close()

    def assert_line(text, expected):
        lines = text.splitlines()
        assert len(lines) >= 2
        assert lines[1] == expected
        assert [s for s in lines if s.startswith('Цикл:')] == [expected]
        assert 'Traceback' not in text

    folder = profile / 'control'
    assert not folder.exists()
    assert 'Цикл:' not in cli_text('absent')
    assert 'Цикл:' not in mcp_text('absent')
    assert not folder.exists()
    folder.mkdir()
    path = folder / 'alpha.json'

    def check(state, expected):
        path.write_text(json.dumps(state, ensure_ascii=False), encoding='utf-8')
        before = (path.read_bytes(), path.stat().st_mtime_ns)
        assert_line(cli_text('alpha'), expected)
        assert (path.read_bytes(), path.stat().st_mtime_ns) == before
        assert_line(mcp_text('alpha'), expected)
        assert (path.read_bytes(), path.stat().st_mtime_ns) == before
        assert sorted(p.name for p in folder.iterdir()) == ['alpha.json']

    for length in (79, 80, 81):
        text = 'Я' * length
        check({'phase': 'executing', 'goal': {'id': 'g-1', 'text': text}, 'leader': 'swarm/smart', 'waiting': 'tasks'},
              'Цикл: executing; цель: g-1 — ' + text[:80] + '; руководитель: swarm/smart; ждёт: tasks')
    check({'phase': ' study\n ', 'goal': {'id': ' g-2\t ', 'text': '  Первая\n  строка\tи   вторая  '}, 'leader': ' swarm/smart\n ', 'waiting': ' ждём\n  штурмана '},
          'Цикл: study; цель: g-2 — Первая строка и вторая; руководитель: swarm/smart; ждёт: ждём штурмана')
    for waiting in ('', ' \n\t '):
        check({'phase': 'idle', 'goal': None, 'leader': ' \n ', 'waiting': waiting},
              'Цикл: idle; цель: нет; руководитель: не выбран')

    for payload in ('{broken', '[]', 'null', '{"phase":"study","goal":42}'):
        path.write_text(payload, encoding='utf-8')
        before = (path.read_bytes(), path.stat().st_mtime_ns)
        for render in (cli_text, mcp_text):
            assert_line(render('alpha'), 'Цикл: состояние недоступно')
            assert (path.read_bytes(), path.stat().st_mtime_ns) == before

    path.write_text(json.dumps({'phase': 'review', 'goal': {'id': 'a', 'text': 'Альфа'}, 'leader': 'swarm/smart', 'waiting': ''}, ensure_ascii=False), encoding='utf-8')
    real_open, real_io_open = builtins.open, io.open
    def guarded(original):
        def opening(file, *args, **kwargs):
            if isinstance(file, (str, bytes, Path)) and Path(file) == path:
                raise PermissionError('test denial')
            return original(file, *args, **kwargs)
        return opening
    before = (path.read_bytes(), path.stat().st_mtime_ns)
    with monkeypatch.context() as patch:
        patch.setattr(builtins, 'open', guarded(real_open))
        patch.setattr(io, 'open', guarded(real_io_open))
        for render in (cli_text, mcp_text):
            assert_line(render('alpha'), 'Цикл: состояние недоступно')
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before

    beta = folder / 'beta.json'
    beta.write_text(json.dumps({'phase': 'planning', 'goal': {'id': 'b', 'text': 'Бета'}, 'leader': 'opencode/big-pickle', 'waiting': 'planner'}, ensure_ascii=False), encoding='utf-8')
    expected_a = 'Цикл: review; цель: a — Альфа; руководитель: swarm/smart'
    expected_b = 'Цикл: planning; цель: b — Бета; руководитель: opencode/big-pickle; ждёт: planner'
    snapshot = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in folder.iterdir()}
    lines = cli_text().splitlines()
    assert len(lines) == 5
    assert 'alpha' in lines[0] and lines[1] == expected_a
    assert 'beta' in lines[2] and lines[3] == expected_b
    assert 'absent' in lines[4]
    assert_line(mcp_text('alpha'), expected_a)
    assert_line(mcp_text('beta'), expected_b)
    assert 'Цикл:' not in cli_text('absent')
    assert 'Цикл:' not in mcp_text('absent')
    assert not (folder / 'absent.json').exists()
    assert {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in folder.iterdir()} == snapshot
