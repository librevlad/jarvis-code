import re
from pathlib import Path
from jarvis_code import conf, db, planner, project, orchestrator, mcp_server
from jarvis_code import __main__ as cli
from jarvis_code.tests.test_jarvis_code import env, make, ADD


def test_cli_mcp_forward_mode_and_show_status(env, monkeypatch, capsys):
    con, tmp = env
    p = make(con, tmp, [ADD])
    class Borrowed:
        def __getattr__(self, name):
            return getattr(con, name)
        def close(self):
            pass
    monkeypatch.setattr(db, 'connect', lambda *a, **k: Borrowed())
    base = conf.load_project_config(p['path'], p['name'])
    monkeypatch.setattr(conf, 'load_project_config', lambda *a, **k: dict(base, mode='deep'))
    seen = []
    def fake_make(connection, row, request, cfg, **kwargs):
        mode = kwargs.get('mode') or cfg.get('mode') or 'normal'
        seen.append(mode)
        return {'id': 'draft', 'mode': mode, 'plan': {'tasks': []}}
    monkeypatch.setattr(planner, 'make', fake_make)
    monkeypatch.setattr(planner, 'summary_md', lambda draft: 'mode=' + draft['mode'])
    monkeypatch.setattr(planner, 'approve', lambda *a, **k: {'id': 'draft', 'plan': {'tasks': []}})
    monkeypatch.setattr(planner, 'drafts', lambda *a: [])
    monkeypatch.setattr(orchestrator, 'run', lambda *a, **k: {'by_state': {}})
    monkeypatch.setattr(mcp_server, 'start_run', lambda *a: 'started')
    monkeypatch.setattr(mcp_server, 'running', lambda *a: 0)
    for command in ('plan', 'do'):
        assert cli.main([command, 'demo', 'request', '--mode', 'fast']) == 0
        assert seen[-1] == 'fast'
        assert cli.main([command, 'demo', 'request']) == 0
        assert seen[-1] == 'deep'
        text = mcp_server.call(command, {'project': 'demo', 'request': 'request', 'mode': 'normal'}, p['path'])
        assert seen[-1] == 'normal'
        assert 'normal' in text
    schemas = {item['name']: item['inputSchema'] for item in mcp_server.tool_list()}
    for name in ('plan', 'do'):
        assert set(schemas[name]['properties']['mode']['enum']) == {'fast', 'normal', 'deep'}
        assert 'mode' not in schemas[name]['required']
    # Neutral keys and titles prevent a task name from satisfying the mode checks.
    for key, mode in [('quick_ui', 'fast'), ('plain_ui', 'normal'), ('careful_ui', 'deep')]:
        assert cli.main(['task', 'demo', key, '--title', 'ui task', '--goal', 'goal', '--mode', mode]) == 0
    rows = {r['key']: dict(r) for r in db.tasks(con, p['id'])}
    assert rows['quick_ui']['mode'] == 'fast'
    assert (rows['quick_ui']['budget'], rows['quick_ui']['per_model']) == (2, 1)
    assert rows['plain_ui']['mode'] == 'normal'
    assert rows['careful_ui']['mode'] == 'deep'
    capsys.readouterr()
    cli._print_status(con, 'demo')
    cli_text = capsys.readouterr().out.lower()
    mcp_text = mcp_server.status_text(con, p).lower()
    for text in (cli_text, mcp_text):
        quick_lines = [line for line in text.splitlines() if 'quick_ui' in line]
        careful_lines = [line for line in text.splitlines() if 'careful_ui' in line]
        plain_lines = [line for line in text.splitlines() if 'plain_ui' in line]
        assert quick_lines and any(re.search(r'\bfast\b', line) for line in quick_lines)
        assert careful_lines and any(re.search(r'\bdeep\b', line) for line in careful_lines)
        assert plain_lines, 'NORMAL task must remain visible'
        assert all(not re.search(r'\b(?:fast|normal|deep)\b', line) for line in plain_lines), 'NORMAL task must have no mode label, even in a DEEP project'
    window = Path(cli.__file__).with_name('window.md').read_text(encoding='utf-8')
    rule = '«быстро», «на скорую руку» → fast; «тщательно», «важное», «без ошибок» → deep; иначе не указывать.'
    assert any(rule in line for line in window.splitlines()), 'Window agent needs the mode-selection rule on one line'
