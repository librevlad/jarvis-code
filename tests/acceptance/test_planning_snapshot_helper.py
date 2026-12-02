from pathlib import Path

from jarvis_code import gitops, project
from jarvis_code.tests.test_planner import env, MUL_TASK, MUL_TEST


def test_recreate_only_plan_at_explicit_sha(env):
    con, p = env
    create = getattr(gitops, 'plan_worktree', None)
    assert callable(create), 'Нужен gitops.plan_worktree(repo, wt_root, sha)'
    root = Path(project.wt_root(p['name']))
    integ = root / '_integration'
    gitops.sync_with_base(str(integ), p['base'])
    project.import_plan(con, p, {'tasks': [MUL_TASK], 'acceptance_files': {MUL_TASK['accept'][0]: MUL_TEST}})
    frozen = gitops.head(str(integ))
    base_head = gitops.head(p['path'])
    worker = root / 'snapshot-worker'
    gitops.git(['worktree', 'add', '--detach', str(worker), frozen], p['path'])
    (worker / 'keep.txt').write_text('worker data', encoding='utf-8')
    expected = root / '_plan'
    first = Path(create(p['path'], str(root), frozen))
    assert first == expected
    assert gitops.head(str(first)) == frozen
    assert gitops.git(['rev-parse', '--abbrev-ref', 'HEAD'], str(first)).strip() == 'HEAD'
    assert (first / MUL_TASK['accept'][0]).read_text(encoding='utf-8') == MUL_TEST
    (first / 'stale.txt').write_text('old', encoding='utf-8')
    (first / 'calc.py').write_text('dirty tracked file', encoding='utf-8')
    original = (integ / 'calc.py').read_text(encoding='utf-8')
    (integ / 'integration_marker.txt').write_text('advanced', encoding='utf-8')
    gitops.commit_all(str(integ), 'advance integration')
    advanced = gitops.head(str(integ))
    assert advanced != frozen
    second = Path(create(p['path'], str(root), frozen))
    assert second == expected
    assert gitops.head(str(second)) == frozen
    assert not (second / 'integration_marker.txt').exists()
    assert not (second / 'stale.txt').exists()
    assert (second / 'calc.py').read_text(encoding='utf-8') == original
    third = Path(create(p['path'], str(root), advanced))
    assert third == expected
    assert gitops.head(str(third)) == advanced
    assert gitops.git(['rev-parse', '--abbrev-ref', 'HEAD'], str(third)).strip() == 'HEAD'
    assert (third / 'integration_marker.txt').read_text(encoding='utf-8') == 'advanced'
    assert (third / MUL_TASK['accept'][0]).read_text(encoding='utf-8') == MUL_TEST
    assert gitops.branch_exists(p['path'], p['integration'])
    assert gitops.git(['rev-parse', '--abbrev-ref', 'HEAD'], str(integ)).strip() == p['integration']
    assert gitops.head(str(integ)) == advanced
    assert gitops.head(p['path']) == base_head
    assert gitops.head(str(worker)) == frozen
    assert (worker / 'keep.txt').read_text(encoding='utf-8') == 'worker data'
