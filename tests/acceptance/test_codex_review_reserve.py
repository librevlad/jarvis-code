import pytest

from jarvis_code import conf, planner, review


VERDICT = 'ВЕРДИКТ: принять\nИсправления:\nнет\nРиски:\nнет\n'


@pytest.mark.parametrize('executor', ['swarm/smart', 'opencode/big-pickle'])
def test_quota_errors_reach_codex_only_after_other_reviewers(monkeypatch, executor):
    monkeypatch.setattr(review, 'build', lambda *a: 'review this change')
    cfg = {'reviewers': list(conf.DEFAULT_REVIEWERS), 'timeouts': {'review': 600}}
    calls = []
    def asker(model, prompt, wt, timeout, e, privacy):
        calls.append(model)
        if model != 'codex':
            raise RuntimeError('429 Free usage limit reached')
        return VERDICT
    result = review.review({'key': 'x'}, cfg, '.', 'base', executor, asker=asker)
    remaining = [r for r in conf.DEFAULT_REVIEWERS if r not in (executor, 'codex')]
    expected = [r for r in remaining if review.provider(r) != review.provider(executor)]
    expected += [r for r in remaining if review.provider(r) == review.provider(executor)]
    assert calls == expected + ['codex']
    assert result['verdict'] == 'accept'
    assert result['model'] == 'codex'


def test_codex_dispatch_uses_shared_read_only_runner(monkeypatch):
    calls = []
    def codex(prompt, wt, timeout):
        calls.append((prompt, wt, timeout))
        return VERDICT
    monkeypatch.setattr(review, 'ask_codex', codex, raising=False)
    monkeypatch.setattr(review, 'ask_opencode', lambda *a, **k: 'wrong backend')
    result = review.ask('codex', 'inspect', 'worktree', 77, None, 'any')
    assert result == VERDICT
    assert len(calls) == 1
    assert calls[0][1:] == ('worktree', 77)
    assert 'inspect' in calls[0][0]
    assert review.SYSTEM in calls[0][0]
    assert planner.ask_codex('plan request', 'plan-worktree', 88) == VERDICT
    assert calls[-1] == ('plan request', 'plan-worktree', 88)
