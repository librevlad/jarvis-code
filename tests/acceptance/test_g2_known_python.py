import pytest

from jarvis_code import gates


@pytest.mark.parametrize('rc', [0, 1])
def test_bare_pytest_does_not_guess_acceptance_python(tmp_path, monkeypatch, rc):
    rel = 'tests/acceptance/test_own.py'
    target = tmp_path / rel
    target.parent.mkdir(parents=True)
    target.write_text('def test_own():\n    assert True\n', encoding='utf-8')
    commands = []
    calls = []
    def run(cmd, **kwargs):
        commands.append(cmd)
        return rc, 'project test output'
    def outcomes(*args, **kwargs):
        calls.append(args)
        return {'collection_errors': [], 'tests': []}
    monkeypatch.setattr(gates.procs, 'run', run)
    monkeypatch.setattr(gates, 'acceptance_outcomes', outcomes)
    problems, output = gates.g2({'accept': [rel]}, {'test': 'pytest -q'}, str(tmp_path))
    assert calls == [], 'Без python_of(cfg) отдельный прогон запрещён'
    assert commands == ['pytest -q']
    assert bool(problems) == bool(rc)
    assert 'project test output' in output
