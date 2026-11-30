import json

import pytest

from jarvis_code import conf, planner, review
from jarvis_code.tests.test_planner import env, cfg_of, plan_text, MUL_TASK, MUL_TEST, ACCEPT_VERDICT


def test_critic_context_is_short_but_entire_plan_survives():
    captured = []
    payload = 'FULL_TEST_BODY_' + 'x' * 41000 + '_END_OF_TEST'
    plan = {'acceptance_files': {'tests/acceptance/test_long.py': payload}, 'tasks': []}
    def asker(model, prompt, *args):
        captured.append(prompt)
        return ACCEPT_VERDICT
    planner.critique('request', plan, 'Ж' * 25000, 'swarm/smart', '.', 300, None, asker)
    prompt = captured[0]
    assert prompt.count('Ж') <= 6000
    assert json.dumps(plan, ensure_ascii=False, indent=1) in prompt


@pytest.mark.parametrize('custom', [False, True])
def test_empty_critic_falls_through_once_with_provider_timeout(env, monkeypatch, custom):
    con, p = env
    cfg = cfg_of(p)
    cfg['planners'] = ['author/model']
    cfg.pop('critics', None)
    cfg['timeouts'] = {'plan': 900, 'plan_total': 1800}
    if custom:
        cfg['timeouts'].update(critic=123, critic_opencode=456)
    monkeypatch.setattr(planner.time, 'monotonic', lambda: 0.0)
    calls = []
    answer = plan_text([MUL_TASK], {MUL_TASK['accept'][0]: MUL_TEST})
    def asker(model, prompt, wt, timeout, e, system):
        if system == planner.SYSTEM:
            return answer
        calls.append((model, timeout))
        return '' if model == 'swarm/smart' else ACCEPT_VERDICT
    draft = planner.make(con, p, 'multiply', cfg, asker=asker, red_check=lambda *a: [], log=lambda *a: None)
    assert calls == [('swarm/smart', 123 if custom else 300), ('opencode/big-pickle', 456 if custom else 600)]
    assert draft['critic']['model'] == 'opencode/big-pickle'
