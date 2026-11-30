import itertools
import json
import pytest
from jarvis_code import db


def test_model_stats_exact_groups_and_filters(tmp_path):
    stats = getattr(db, 'model_stats', None)
    assert callable(stats), 'Нужна db.model_stats'
    con = db.connect(str(tmp_path / 'stats.db'))
    try:
        for pid, name in ((1, 'p'), (2, 'q')):
            con.execute("insert into project(id,name,path,created) values (?,?,?,'stamp')", (pid, name, str(tmp_path / name)))
        tasks = [(1, 1, 'feature', 'python', ['a.py']), (2, 1, 'fix', 'typescript', ['a.ts']), (3, 1, 'fix', 'typescript', ['b.tsx']), (4, 2, 'feature', '', ['legacy.py']), (5, 1, 'docs', 'text', ['readme.md'])]
        for tid, pid, kind, lang, files in tasks:
            con.execute("insert into task(id,project_id,key,title,goal,files,kind,lang,state,created,updated) values (?,?,?,'t','g',?,?,?,'ready','stamp','stamp')", (tid, pid, str(tid), json.dumps(files), kind, lang))
        def attempt(tid, n, model, outcome, secs, tokens, signature='', finished='done'):
            con.execute("insert into attempt(task_id,n,model,branch,worktree,base_commit,started,finished,outcome,signature,secs,tokens) values (?,?,?,'b','w','c','start',?,?,?,?,?)", (tid, n, model, finished, outcome, signature, secs, tokens))
        attempt(1, 1, 'excluded', 'interrupted', 99999, 99999)
        attempt(1, 2, 'excluded', 'quota', 99999, 99999)
        attempt(1, 3, 'A', 'accepted', 60, 100)
        attempt(2, 1, 'A', 'rejected', 120, 200, 'g2|failed')
        attempt(2, 2, 'B', 'accepted', 180, 300)
        attempt(3, 1, 'B', 'rejected', 60, 400, 'review|fix')
        attempt(3, 2, 'B', 'executor_error', 120, 500, 'executor_error')
        attempt(3, 3, 'B', 'accepted', 240, 600)
        attempt(4, 1, 'A', 'accepted', 180, 300)
        attempt(5, 1, 'A', 'conflict', 60, 0)
        attempt(5, 2, 'A', 'reverted', 60, 0)
        attempt(5, 3, 'excluded', None, 99999, 99999, finished=None)
        db.score(con, 'fake-executor', 'executor', True, True, False, 99999)
        before = con.total_changes
        rows = stats(con)
        metrics = ('attempts', 'accepted', 'first_try', 'rejected_gates', 'rejected_review', 'errors', 'avg_min', 'avg_tokens')
        actual = {(r['model'], r['kind'], r['lang']): tuple(r[k] for k in metrics) for r in rows}
        assert actual == {('A', 'feature', 'python'): (2, 2, 2, 0, 0, 0, 2.0, 200), ('A', 'fix', 'typescript'): (1, 0, 0, 1, 0, 0, 2.0, 200), ('B', 'fix', 'typescript'): (4, 2, 0, 0, 1, 1, 2.5, 450), ('A', 'docs', 'text'): (2, 0, 0, 0, 0, 0, 1.0, 0)}
        assert [r['attempts'] for r in rows] == [4, 2, 2, 1]
        assert all(isinstance(r, dict) for r in rows)
        p_rows = stats(con, project='p', by=('model',))
        assert {r['model']: (r['attempts'], r['accepted'], r['first_try'], r['avg_min'], r['avg_tokens']) for r in p_rows} == {'A': (4, 1, 1, 1.2, 75), 'B': (4, 2, 0, 2.5, 450)}
        q_rows = stats(con, project='q', by=('project', 'lang'))
        assert len(q_rows) == 1 and q_rows[0]['project'] == 'q' and q_rows[0]['lang'] == 'python'
        assert q_rows[0]['first_try'] == 1
        dimensions = ('model', 'kind', 'lang', 'project')
        for size in range(5):
            for by in itertools.combinations(dimensions, size):
                grouped = stats(con, by=by)
                assert sum(r['attempts'] for r in grouped) == 9
                assert sum(r['accepted'] for r in grouped) == 4
                assert sum(r['first_try'] for r in grouped) == 2
                assert sum(r['rejected_gates'] for r in grouped) == 1
                assert sum(r['rejected_review'] for r in grouped) == 1
                assert sum(r['errors'] for r in grouped) == 1
                assert all(set(r) == set(by) | set(metrics) for r in grouped)
                assert len({tuple(r[k] for k in by) for r in grouped}) == len(grouped)
                assert [r['attempts'] for r in grouped] == sorted((r['attempts'] for r in grouped), reverse=True)
        total = stats(con, by=())[0]
        assert total['avg_min'] == 2.0
        assert total['avg_tokens'] == pytest.approx(2400 / 9)
        assert stats(con, project='missing') == []
        for bad in (('unknown',), ('model', 'model'), ('model; DROP TABLE task',)):
            with pytest.raises(ValueError, match='by'):
                stats(con, by=bad)
        assert con.total_changes == before
        assert db.task_row(con, 4)['lang'] == ''
        con.execute('delete from attempt')
        assert stats(con) == [] and stats(con, by=()) == []
    finally:
        con.close()
