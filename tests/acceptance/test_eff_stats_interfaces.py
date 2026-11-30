import contextlib
import io
import re
import pytest
from jarvis_code import conf, db, project, mcp_server
from jarvis_code.__main__ import main


def test_stats_cli_mcp_and_task_kind(tmp_path, monkeypatch):
    schemas = {t['name']: t['inputSchema'] for t in mcp_server.tool_list()}
    assert 'stats' in schemas, 'MCP должен публиковать stats'
    assert {'project', 'by'} <= set(schemas['stats']['properties'])
    assert not schemas['stats'].get('required')
    path = str(tmp_path / 'jc.db')
    monkeypatch.setattr(conf, 'DB_PATH', path)
    monkeypatch.setattr(conf, 'WT_DIR', str(tmp_path / 'workers'))
    con = db.connect(path)
    for pid, name in ((1, 'p'), (2, 'q')):
        con.execute("insert into project(id,name,path,created) values (?,?,?,'stamp')", (pid, name, str(tmp_path / name)))
        tid = project.add_task(con, db.project(con, name), 't', 'title', 'goal', files=['a.py'], kind='fix')
        con.execute("insert into attempt(task_id,n,model,branch,worktree,base_commit,started,finished,outcome,secs,tokens) values (?,1,?,'b','w','c','start','done','accepted',90,120)", (tid, 'brain-' + name))
    db.score(con, 'judge-global', 'reviewer', True, False, False, 4)
    db.score(con, 'obsolete-executor', 'executor', True, True, False, 4)
    con.close()
    def cli(args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = main(args)
        return rc, out.getvalue().strip(), err.getvalue()
    rc, text, err = cli(['stats'])
    assert rc == 0 and not err
    for header in ('модель', 'тип', 'язык', 'попыток', 'принято', '%', 'с первой', 'отклонено проверками', 'вторым мнением', 'ошибок', 'мин', 'токены'):
        assert header in text.lower()
    assert 'brain-p' in text and 'brain-q' in text
    assert 'fix' in text and 'python' in text
    assert re.search(r'100(?:[.,]0)?\s*%?', text)
    assert re.search(r'1[.,]5', text) and '120' in text
    assert 'judge-global' in text and 'obsolete-executor' not in text
    assert text.index('judge-global') > max(text.index('brain-p'), text.index('brain-q'))
    cwd = str(tmp_path / 'unregistered')
    assert mcp_server.call('stats', {}, cwd).strip() == text
    rc, filtered, err = cli(['stats', '--project', 'p', '--by', 'project,model'])
    assert rc == 0 and not err
    assert 'проект' in filtered.lower() and 'brain-p' in filtered and 'brain-q' not in filtered
    assert mcp_server.call('stats', {'project': 'p', 'by': 'project,model'}, cwd).strip() == filtered
    rc, empty, err = cli(['stats', '--project', 'missing'])
    assert rc == 0 and 'нет данных' in empty.lower()
    rc, _, err = cli(['stats', '--by', 'bad'])
    assert rc == 1 and 'by' in err
    with pytest.raises(ValueError, match='by'):
        mcp_server.call('stats', {'by': 'bad'}, cwd)
    rc, _, err = cli(['task', 'p', 'cli-kind', '--title', 't', '--goal', 'g', '--files', 'a.ps1,b.psm1', '--kind', 'chore'])
    assert rc == 0 and not err
    rc, _, err = cli(['task', 'p', 'cli-default', '--title', 't', '--goal', 'g'])
    assert rc == 0 and not err
    con = db.connect(path)
    try:
        rows = {r['key']: r for r in db.tasks(con, 1)}
        assert (rows['cli-kind']['kind'], rows['cli-kind']['lang']) == ('chore', 'powershell')
        assert rows['cli-default']['kind'] == 'feature'
    finally:
        con.close()
