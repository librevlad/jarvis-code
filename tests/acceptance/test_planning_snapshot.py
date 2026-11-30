from pathlib import Path

import pytest

from jarvis_code import conf, context, db, gitops, orchestrator, planner, project
from jarvis_code.tests.test_planner import env, cfg_of, MUL_TASK, MUL_TEST


class StopPlanning(BaseException):
    pass


@pytest.mark.parametrize('operation', ['make', 'split'])
def test_planner_reads_recreated_detached_integration_snapshot(env, monkeypatch, operation):
    con, p = env
    cfg = cfg_of(p)
    integ = Path(project.wt_root(p['name'])) / '_integration'
    gitops.sync_with_base(str(integ), p['base'])
    project.import_plan(con, p, {'tasks': [MUL_TASK], 'acceptance_files': {MUL_TASK['accept'][0]: MUL_TEST}})
    task = orchestrator.task_dict(db.tasks(con, p['id'])[0])
    expected = Path(project.wt_root(p['name'])) / '_plan'
    heads = []
    ctx_dirs = []
    real_build = context.build
    def build(con, prow, request, config, wt, *args, **kwargs):
        ctx_dirs.append(Path(wt))
        return real_build(con, prow, request, config, wt, *args, **kwargs)
    monkeypatch.setattr(context, 'build', build)
    def asker(model, prompt, wt, *args):
        assert Path(wt) == expected, 'Модель не должна читать рабочую копию _integration'
        assert not (Path(conf.LOCK_DIR) / (p['name'] + '.integ.lock')).exists()
        assert gitops.git(['rev-parse', '--abbrev-ref', 'HEAD'], wt).strip() == 'HEAD'
        assert gitops.head(wt) == gitops.head(str(integ))
        assert not (expected / 'stale.txt').exists()
        assert (expected / 'tests/acceptance/test_mul.py').read_text(encoding='utf-8') == MUL_TEST
        heads.append(gitops.head(wt))
        raise StopPlanning()
    def invoke():
        with pytest.raises(StopPlanning):
            if operation == 'make':
                planner.make(con, p, 'multiply', cfg, asker=asker, log=lambda *a: None)
            else:
                planner.split(con, p, task, cfg, asker=asker, log=lambda *a: None)
    invoke()
    (expected / 'stale.txt').write_text('old planning data', encoding='utf-8')
    (integ / 'integration_marker.txt').write_text('new head', encoding='utf-8')
    gitops.commit_all(str(integ), 'integration advanced')
    invoke()
    assert heads[0] != heads[1]
    assert ctx_dirs == [expected, expected]
    assert (expected / 'integration_marker.txt').read_text(encoding='utf-8') == 'new head'
