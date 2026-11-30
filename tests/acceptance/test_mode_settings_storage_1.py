import copy
import json
from jarvis_code import conf


def test_mode_configuration(tmp_path, monkeypatch):
    monkeypatch.setattr(conf, 'find_pytest_python', lambda: 'python')
    monkeypatch.setattr(conf, 'PROFILE', str(tmp_path / 'profile'))
    base = conf.default_project_config()
    assert base.get('mode') == 'normal'
    assert conf.DEFAULT_MODE == 'normal'
    assert set(conf.MODES) == {'fast', 'normal', 'deep'}
    before = copy.deepcopy(base)
    modes_before = copy.deepcopy(conf.MODES)
    fast = conf.apply_mode(base, 'fast')
    assert fast['planners'] == ['swarm/smart', 'opencode/big-pickle']
    assert (fast['budget'], fast['per_model']) == (2, 1)
    assert fast['review'] == 'off'
    assert fast['plan_critic'] == 'off'
    assert fast['plan_max_fixes'] == 2
    assert fast['timeouts']['executor'] == 900
    assert fast['timeouts']['plan'] == 300
    assert fast['timeouts']['plan_total'] == 600
    deep = conf.apply_mode(base, 'deep')
    assert deep['plan_critic'] == 'required'
    assert deep['review'] == 'required'
    assert deep['review_quorum'] == 2
    assert (deep['budget'], deep['per_model']) == (6, 3)
    assert deep['timeouts']['executor'] == 2400
    for value in (None, '', 'typo', 'normal'):
        assert conf.normalize_mode(value) == 'normal'
        assert conf.apply_mode(base, value) == base
    fast['timeouts']['test'] = 1
    fast['protected'].append('sentinel')
    fast['models'].append('custom/model')
    assert base == before
    assert conf.MODES == modes_before
    assert conf.default_project_config() == before
    config_path = tmp_path / conf.PROJECT_FILE
    config_path.write_text(json.dumps({'mode': 'deep', 'timeouts': {'test': 71}}), encoding='utf-8')
    loaded = conf.load_project_config(str(tmp_path))
    assert loaded['mode'] == 'deep'
    assert loaded['timeouts']['test'] == 71
    assert loaded['timeouts']['executor'] == before['timeouts']['executor']
    assert loaded['review'] == before['review']
    for value in ('', 'typo', None):
        config_path.write_text(json.dumps({'mode': value}), encoding='utf-8')
        assert conf.load_project_config(str(tmp_path))['mode'] == 'normal'
