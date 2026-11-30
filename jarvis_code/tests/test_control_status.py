"""The status line of the control loop: `jarvis-code status` and the MCP status tool (owner, 30.11.2026).

status_line reads <profile>/control/<project>.json as it is: no file — nothing to show, an unreadable or wrongly
shaped one — «состояние недоступно», never a fresh idle over an error. It never writes the state and never asks
the models, and CLI and MCP must render the very same line right after the project's header.
"""
import builtins
import contextlib
import io
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from jarvis_code import __main__ as cli, conf, control, db, mcp_server, navigator, planner, project, runner  # noqa: E402


def forbidden_change(*args, **kwargs):
    raise AssertionError("статус не пишет состояние, не идёт по автомату и не спрашивает модели")


@pytest.fixture
def env(tmp_path, monkeypatch):
    prof = tmp_path / "profile"
    for k, v in (("PROFILE", prof), ("DB_PATH", prof / "jc.db"), ("WT_DIR", prof / "wt"), ("LOCK_DIR", prof / "locks")):
        monkeypatch.setattr(conf, k, str(v))
    monkeypatch.setattr(mcp_server, "running", lambda *a, **k: 0)
    monkeypatch.setattr(planner, "drafts", lambda *a: [])
    for module, names in ((control, ("save", "tick", "step", "load", "lead")),
                          (planner, ("ask", "ask_codex", "ask_opencode")), (navigator, ("ask",)),
                          (runner, ("opencode", "prepare", "ensure_service"))):
        for name in names:
            monkeypatch.setattr(module, name, forbidden_change)
    con = db.connect()
    yield con, prof
    con.close()


def make_project(con, prof, name, state=None):
    project.create(con, name, name, str(prof / name))
    path = prof / "control" / f"{name}.json"
    if state is not None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    return path


def cli_text(name=None):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        assert cli.main(["status"] + ([name] if name else [])) == 0
    assert "Traceback" not in err.getvalue()
    return out.getvalue()


def mcp_text(con, name):
    return mcp_server.status_text(con, db.project(con, name))


def renderings(path, cli_out, mcp_out):
    """The status line both renderers show, plus the untouched file."""
    for out in (cli_out, mcp_out):
        lines = out.splitlines()
        assert len(lines) >= 2
        assert lines[1].startswith("Цикл:")
        assert not lines[1].startswith("  ")
        assert [s for s in lines if s.startswith("Цикл:")] == [lines[1]]
    assert cli_out.splitlines()[1] == mcp_out.splitlines()[1]
    return (path.read_bytes(), path.stat().st_mtime_ns)


def write_payload(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(payload, bytes):
        path.write_bytes(payload)
    else:
        path.write_text(payload, encoding="utf-8")


def test_full_contract_is_read_only(env):
    con, prof = env
    state = {"phase": "executing", "goal": {"id": "g-1", "text": "Сделать mul(a, b)"}, "leader": "swarm/smart",
             "waiting": "исполнители работают над задачами цели"}
    path = make_project(con, prof, "alpha", state)
    expected = "Цикл: executing; цель: g-1 — Сделать mul(a, b); руководитель: swarm/smart; ждёт: исполнители работают над задачами цели"
    before = renderings(path, cli_text("alpha"), mcp_text(con, "alpha"))
    assert cli_text("alpha").splitlines()[1] == expected and mcp_text(con, "alpha").splitlines()[1] == expected
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before
    assert sorted(p.name for p in (prof / "control").iterdir()) == ["alpha.json"]     # no .tmp, no extras


def test_empty_and_missing_fields_fall_back(env):
    con, prof = env
    cases = [({"phase": "idle", "goal": None}, "Цикл: idle; цель: нет; руководитель: не выбран"),
             ({"phase": "idle"}, "Цикл: idle; цель: нет; руководитель: не выбран"),
             ({"phase": " review\n", "goal": None, "leader": ""}, "Цикл: review; цель: нет; руководитель: не выбран"),
             ({"phase": "review", "goal": None, "leader": "  \n\t "}, "Цикл: review; цель: нет; руководитель: не выбран"),
             ({"phase": "review", "goal": None, "leader": "swarm/smart"},
              "Цикл: review; цель: нет; руководитель: swarm/smart"),
             ({"phase": "planning", "goal": {"id": "b", "text": "Бета"}, "leader": "x/y", "waiting": ""},
              "Цикл: planning; цель: b — Бета; руководитель: x/y"),
             ({"phase": "planning", "goal": {"id": "b", "text": "Бета"}, "leader": "x/y", "waiting": " \n\t "},
              "Цикл: planning; цель: b — Бета; руководитель: x/y")]
    for i, (state, expected) in enumerate(cases):
        path = make_project(con, prof, f"c{i}", state)
        before = renderings(path, cli_text(f"c{i}"), mcp_text(con, f"c{i}"))
        assert cli_text(f"c{i}").splitlines()[1] == expected, state
        assert mcp_text(con, f"c{i}").splitlines()[1] == expected, state
        assert (path.read_bytes(), path.stat().st_mtime_ns) == before


def test_cyrillic_and_unicode_whitespace(env):
    con, prof = env
    state = {"phase": " consult\u00a0", "goal": {"id": " цель-1\u2028", "text": "  Первая\u00a0строка\n  и вторая  "},
             "leader": " swarm/smart\u00a0", "waiting": " ждём\u00a0штурмана "}
    path = make_project(con, prof, "alpha", state)
    expected = "Цикл: consult; цель: цель-1 — Первая строка и вторая; руководитель: swarm/smart; ждёт: ждём штурмана"
    before = renderings(path, cli_text("alpha"), mcp_text(con, "alpha"))
    assert cli_text("alpha").splitlines()[1] == expected
    assert mcp_text(con, "alpha").splitlines()[1] == expected
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before


def test_normalization_happens_before_truncation(env):
    con, prof = env
    path = make_project(con, prof, "alpha", {"phase": "executing", "goal": {"id": "g", "text": " A\n" + "Я" * 79},
                                             "leader": "m"})
    before = renderings(path, cli_text("alpha"), mcp_text(con, "alpha"))
    text = cli_text("alpha").splitlines()[1].split(" — ", 1)[1].split("; руководитель:")[0]
    assert text == "A " + "Я" * 78 and len(text) == 80
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before
    spaces = make_project(con, prof, "beta", {"phase": "executing", "goal": {"id": "g", "text": "  A  " + "Я" * 77},
                                              "leader": "m"})
    text = cli_text("beta").splitlines()[1].split(" — ", 1)[1].split("; руководитель:")[0]
    assert text == "A " + "Я" * 77 and len(text) == 79              # the run of spaces is one space, nothing cut


@pytest.mark.parametrize("length", (79, 80, 81))
def test_goal_text_boundaries(env, length):
    con, prof = env
    path = make_project(con, prof, "alpha", {"phase": "executing", "goal": {"id": f"g-{length}", "text": "Я" * length},
                                             "leader": "swarm/smart", "waiting": "tasks"})
    before = renderings(path, cli_text("alpha"), mcp_text(con, "alpha"))
    expected = ("Цикл: executing; цель: g-" + str(length) + " — " + "Я" * min(length, 80)
                + "; руководитель: swarm/smart; ждёт: tasks")
    assert cli_text("alpha").splitlines()[1] == expected
    assert mcp_text(con, "alpha").splitlines()[1] == expected
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before


@pytest.mark.parametrize("payload", ["{broken", "[]", "null", "42", '"study"',
                                     '{"phase":"study","goal":42}',
                                     '{"phase":42,"goal":null}',
                                     '{"phase":"  ","goal":null}',
                                     '{"goal":null}',
                                     '{"phase":"study","goal":{"id":"a"}}',
                                     '{"phase":"study","goal":{"id":"a","text":7}}',
                                     '{"phase":"study","goal":null,"leader":7}',
                                     '{"phase":"study","goal":null,"waiting":7}'])
def test_broken_state_never_shows_a_fresh_idle(env, payload):
    con, prof = env
    path = make_project(con, prof, "alpha", None)
    path.parent.mkdir(parents=True, exist_ok=True)
    write_payload(path, payload)
    before = (path.read_bytes(), path.stat().st_mtime_ns)
    for out in (cli_text("alpha"), mcp_text(con, "alpha")):
        assert out.splitlines()[1] == "Цикл: состояние недоступно", payload
        assert "Traceback" not in out
        assert (path.read_bytes(), path.stat().st_mtime_ns) == before
    assert control.status_line("alpha") == "Цикл: состояние недоступно"


def test_missing_state_file_stays_silent(env):
    con, prof = env
    make_project(con, prof, "absent")
    assert not (prof / "control").exists()
    assert control.status_line("absent") == ""
    assert "Цикл:" not in cli_text("absent") and "Цикл:" not in mcp_text(con, "absent")
    assert not (prof / "control").exists()                       # status never creates the folder


def test_read_errors_are_not_tracebacks(env, monkeypatch):
    con, prof = env
    path = make_project(con, prof, "alpha", {"phase": "review", "goal": {"id": "a", "text": "Альфа"},
                                             "leader": "swarm/smart"})
    before = (path.read_bytes(), path.stat().st_mtime_ns)
    with monkeypatch.context() as patch:
        real = builtins.open

        def denied(file, *args, **kwargs):
            if isinstance(file, (str, bytes, os.PathLike)) and os.fspath(file) == str(path):
                raise PermissionError("нет доступа")
            return real(file, *args, **kwargs)
        patch.setattr(builtins, "open", denied)
        patch.setattr(io, "open", denied)
        assert control.status_line("alpha") == "Цикл: состояние недоступно"
        assert cli_text("alpha").splitlines()[1] == "Цикл: состояние недоступно"
        assert mcp_text(con, "alpha").splitlines()[1] == "Цикл: состояние недоступно"
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before
    path.write_bytes(b'{"phase": "study", "goal": null}\xff\xfe')  # not UTF-8: no traceback, no invented phase
    for out in (cli_text("alpha"), mcp_text(con, "alpha")):
        assert out.splitlines()[1] == "Цикл: состояние недоступно"
    path.unlink()
    path.mkdir()                                                 # a folder where the state file should be
    for out in (cli_text("alpha"), mcp_text(con, "alpha")):
        assert out.splitlines()[1] == "Цикл: состояние недоступно"


def test_project_list_and_single_agree(env):
    con, prof = env
    make_project(con, prof, "alpha", {"phase": "review", "goal": {"id": "a", "text": "Альфа"},
                                              "leader": "swarm/smart", "waiting": ""})
    beta = make_project(con, prof, "beta", {"phase": "planning", "goal": {"id": "b", "text": "Бета"},
                                            "leader": "opencode/big-pickle", "waiting": "planner"})
    make_project(con, prof, "absent")
    lines = cli_text().splitlines()
    assert len(lines) == 5 and "alpha" in lines[0] and "beta" in lines[2] and "absent" in lines[4]
    assert lines[1] == cli_text("alpha").splitlines()[1] == mcp_text(con, "alpha").splitlines()[1]
    assert lines[3] == cli_text("beta").splitlines()[1] == mcp_text(con, "beta").splitlines()[1]
    assert lines[4].startswith("■ absent") and "Цикл:" not in lines[4]
    assert "Цикл:" not in cli_text("absent") and "Цикл:" not in mcp_text(con, "absent")
    assert not (prof / "control" / "absent.json").exists()
    snapshot = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in (prof / "control").iterdir()}
    cli_text()
    assert {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in (prof / "control").iterdir()} == snapshot


def test_cycle_line_follows_the_header_before_the_tasks(env):
    con, prof = env
    p = make_project(con, prof, "alpha", {"phase": "study", "goal": {"id": "g", "text": "Цель"}, "leader": "x/y"})
    project.add_task(con, db.project(con, "alpha"), "add", "сложение", "add(a, b)")
    lines = cli_text("alpha").splitlines()
    assert "■ alpha" in lines[0] and lines[1] == "Цикл: study; цель: g — Цель; руководитель: x/y"
    assert lines[2].startswith("  add")                          # задача идёт после строки цикла
    assert mcp_text(con, "alpha").splitlines()[1] == lines[1]