import sqlite3
from jarvis_code import db, project


def test_language_and_task_metadata(tmp_path):
    infer = getattr(project, 'lang_of', None)
    assert callable(infer), 'Нужна чистая project.lang_of(files)'
    mapping = {'py': 'python', 'ps1': 'powershell', 'psm1': 'powershell', 'ts': 'typescript', 'tsx': 'typescript', 'js': 'javascript', 'mjs': 'javascript', 'vue': 'vue', 'kt': 'kotlin', 'kts': 'kotlin', 'sh': 'shell', 'md': 'text', 'txt': 'text', 'json': 'config', 'toml': 'config', 'yaml': 'config', 'yml': 'config', 'ini': 'config', 'rs': 'rs'}
    for ext, language in mapping.items():
        assert infer(['src/file.' + ext]) == language
        assert infer(['src/**/*.' + ext.upper()]) == language
    cases = [([], ''), (['README'], ''), (['src/*'], ''), (['a.py', 'b.ts', 'c.tsx'], 'typescript'), (['a.ts', 'b.py'], 'typescript'), (['a.py', 'b.ts'], 'python'), (['a.ps1', 'b.py', 'c.psm1'], 'powershell'), (['a.yml', 'b.py', 'c.toml'], 'config'), (['a.md', 'b.txt', 'c.py'], 'text'), (['a.rs', 'b.go'], 'rs')]
    for files, expected in cases:
        before = list(files)
        assert infer(files) == expected
        assert files == before
    path = str(tmp_path / 'old.db')
    old = sqlite3.connect(path)
    old.executescript(db.SCHEMA)
    old.execute("insert into project(id,name,path,created) values (1,'p',?,'stamp')", (str(tmp_path),))
    old.execute("insert into task(project_id,key,title,goal,files,state,created,updated) values (1,'old','old','old','[\"old.py\"]','ready','stamp','stamp')")
    old.commit()
    old.close()
    con = db.connect(path)
    try:
        columns = {r['name'] for r in con.execute('pragma table_info(task)')}
        assert {'kind', 'lang'} <= columns
        legacy = db.tasks(con, 1)[0]
        assert legacy['kind'] == 'feature'
        assert legacy['files'] == '["old.py"]'
        p = db.project(con, 'p')
        tid = project.add_task(con, p, 'fix1', 'fix', 'goal', files=['a.ts', 'b.py', 'c.tsx'], kind='fix')
        row = db.task_row(con, tid)
        assert (row['kind'], row['lang']) == ('fix', 'typescript')
        ids = project.import_plan(con, p, {'tasks': [{'key': 'docs1', 'goal': 'g', 'files': ['guide.md'], 'kind': 'docs'}, {'key': 'default1', 'goal': 'g', 'files': []}]})
        assert [(db.task_row(con, i)['kind'], db.task_row(con, i)['lang']) for i in ids] == [('docs', 'text'), ('feature', '')]
    finally:
        con.close()
    con = db.connect(path)
    try:
        assert len(db.tasks(con, 1)) == 4
        assert db.tasks(con, 1)[1]['kind'] == 'fix'
    finally:
        con.close()
