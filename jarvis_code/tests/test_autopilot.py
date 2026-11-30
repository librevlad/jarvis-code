"""The autopilot and the self-update path: a tick decides from facts (network, lock, open tasks, backlog) and calls
`python -m jarvis_code` — here a fake caller records the calls instead."""
import importlib
import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from jarvis_code import autopilot, conf, db, gitops, orchestrator  # noqa: E402
from jarvis_code.tests.test_jarvis_code import ADD, MUL, Fake, GOOD_ADD, GOOD_MUL, env, make  # noqa: E402,F401


@pytest.fixture
def ap(env, monkeypatch, tmp_path):
    con, tmp = env
    live = tmp_path / "live"
    (live / "jarvis_code").mkdir(parents=True)
    (live / "jarvis_code" / "__main__.py").write_text("", encoding="utf-8")
    Path(conf.PROFILE).mkdir(parents=True, exist_ok=True)
    Path(conf.PROFILE, "autopilot.json").write_text(json.dumps({"projects": {"demo": {"live": str(live)}}}),
                                                    encoding="utf-8")
    monkeypatch.setattr(autopilot, "ensure_router", lambda: "up")      # no real swarm router in tests
    return con, tmp, str(live)


class Caller:
    """Answers like the real commands; `crash` — roots whose code raises."""

    def __init__(self, crash=(), plan_ok=True):
        self.calls, self.crash, self.plan_ok = [], set(crash), plan_ok

    def __call__(self, args, root):
        if args[0] == "control":                     # the live code has no controlling model yet
            if "control" not in self.crash:
                return 2, "jarvis-code: error: argument cmd: invalid choice: 'control'"
            self.calls.append(("control", root))
            return 1, "Traceback (most recent call last):\nKeyError"
        self.calls.append((args[0], root))
        if root in self.crash:
            return 1, "Traceback (most recent call last):\n  ...\nImportError: boom"
        if args[0] == "plan":
            return (0, "План …\nчерновик 1; утвердить") if self.plan_ok else (1, "ошибка: ни один планировщик")
        if args[0] == "approve":
            return 0, "план 1 утверждён: задач 1"
        return 0, "итог: accepted: 1"


def test_offline_tick_touches_nothing(ap):
    caller = Caller()
    assert autopilot.tick(caller, is_online=lambda: False) == ["offline"]
    assert caller.calls == []


def test_busy_project_is_left_to_its_run(ap):
    con, tmp, live = ap
    make(con, tmp, [ADD])
    Path(conf.LOCK_DIR).mkdir(parents=True, exist_ok=True)
    Path(conf.LOCK_DIR, "demo.lock").write_text(str(os.getpid()), encoding="utf-8")
    caller = Caller()
    assert autopilot.tick(caller, is_online=lambda: True) == ["demo:busy"]
    assert caller.calls == []


def test_open_tasks_run_on_live_code_and_fall_back_to_stable(ap):
    con, tmp, live = ap
    make(con, tmp, [ADD])
    caller = Caller()
    assert autopilot.tick(caller, is_online=lambda: True) == ["demo:run"]
    assert caller.calls == [("run", live)]
    broken = Caller(crash={live})                        # a bad self-change: the queue goes on with stable code
    autopilot.tick(broken, is_online=lambda: True)
    assert broken.calls == [("run", live), ("run", conf.ROOT)]
    assert "упала" in Path(conf.PROFILE, "logs", "autopilot.log").read_text(encoding="utf-8")


def test_idle_project_takes_the_next_request_from_the_backlog(ap):
    con, tmp, live = ap
    make(con, tmp, [ADD])
    con.execute("update task set state='accepted'")
    d = Path(autopilot.backlog_dir("demo"))
    d.mkdir(parents=True)
    (d / "002-second.md").write_text("второе", encoding="utf-8")
    (d / "001-first.md").write_text("первое", encoding="utf-8")
    caller = Caller()
    assert autopilot.tick(caller, is_online=lambda: True) == ["demo:planned", "demo:run"]
    assert caller.calls == [("plan", live), ("approve", live), ("run", live)]
    assert (d / "done" / "001-first.md").exists() and (d / "002-second.md").exists()


def test_a_request_that_cannot_be_planned_goes_to_failed_after_three_tries(ap):
    con, tmp, live = ap
    make(con, tmp, [ADD])
    con.execute("update task set state='accepted'")
    d = Path(autopilot.backlog_dir("demo"))
    d.mkdir(parents=True)
    (d / "001-hard.md").write_text("трудное", encoding="utf-8")
    caller = Caller(plan_ok=False)
    for _ in range(3):
        assert autopilot.tick(caller, is_online=lambda: True) == ["demo:plan_failed"]
    assert (d / "failed" / "001-hard.md").exists()
    assert autopilot.tick(caller, is_online=lambda: True) == ["demo:idle"]


def test_auto_mode_promotes_every_accepted_task_despite_a_stuck_one(env):
    """Self-development: an accepted task reaches the base branch at once, a task nobody could do does not hold
    the others back (before: only when every task of the project was accepted)."""
    con, tmp = env
    stuck = {"key": "stuck", "title": "не выйдет", "goal": "x", "files": ["calc.py"],
             "accept": ["tests/acceptance/test_mul.py"]}
    p = make(con, tmp, [stuck, ADD], merge="auto")
    fake = Fake({"calc.py": "x = 1\n"}, {"calc.py": "x = 1\n"}, {"calc.py": "x = 1\n"}, {"calc.py": "x = 1\n"},
                {"calc.py": "x = 1\n"}, {"calc.py": "x = 1\n"}, {"calc.py": GOOD_ADD})
    orchestrator.run(con, "demo", executor=lambda wt, *a, **k: fake(wt, *a, **k) if "stuck" in wt
                     else Fake({"calc.py": GOOD_ADD})(wt, *a, **k), log=lambda *_: None)
    states = {t["key"]: t["state"] for t in db.tasks(con, p["id"])}
    assert states["add"] == "accepted" and states["stuck"] != "accepted"
    assert Path(p["path"], "calc.py").read_text(encoding="utf-8") == GOOD_ADD


def test_jc_home_moves_the_environment_not_the_code(monkeypatch, tmp_path):
    monkeypatch.setenv("JC_HOME", str(tmp_path))
    monkeypatch.delenv("JC_PROFILE", raising=False)
    try:
        c = importlib.reload(conf)
        assert c.HOME == str(tmp_path)
        assert c.PROFILE == os.path.join(str(tmp_path), "agent-data", "jarvis-code")
        assert c.OPENCODE.startswith(str(tmp_path)) and c.VENV_PYTHON.startswith(str(tmp_path))
        assert c.ROOT == os.path.dirname(os.path.dirname(os.path.abspath(c.__file__)))
    finally:
        monkeypatch.delenv("JC_HOME")
        importlib.reload(conf)


def test_a_crashing_controller_does_not_stop_the_queue(ap):
    con, tmp, live = ap
    make(con, tmp, [ADD])
    caller = Caller(crash={"control"})
    assert autopilot.tick(caller, is_online=lambda: True) == ["demo:control_crashed", "demo:run"]
    assert caller.calls == [("control", live), ("run", live)]


def test_with_a_control_loop_the_backlog_is_its_own(ap):
    con, tmp, live = ap
    make(con, tmp, [ADD])
    con.execute("update task set state='accepted'")
    d = Path(autopilot.backlog_dir("demo"))
    d.mkdir(parents=True)
    (d / "001-first.md").write_text("первое", encoding="utf-8")
    calls = []

    def caller(args, root):
        calls.append(args[0])
        return 0, "управляющий цикл demo: idle"
    assert autopilot.tick(caller, is_online=lambda: True) == ["demo:control", "demo:idle"]
    assert calls == ["control"] and (d / "001-first.md").exists()


def test_a_router_that_is_down_after_a_reboot_is_started(monkeypatch, tmp_path):
    monkeypatch.setattr(conf, "PROFILE", str(tmp_path))
    monkeypatch.setattr(conf, "HOME", str(tmp_path))
    started, state = [], {"up": False}
    assert autopilot.ensure_router(up=lambda: state["up"], start=lambda: started.append(1), wait=3,
                                   sleep=lambda s: None) == "no_config"           # not this machine's router
    (tmp_path / "swarm" / "configs").mkdir(parents=True)
    (tmp_path / "swarm" / "configs" / "icg-laptop.json").write_text("{}", encoding="utf-8")

    def start():
        started.append(1)
        state["up"] = True
    assert autopilot.ensure_router(up=lambda: state["up"], start=start, wait=3, sleep=lambda s: None) == "started"
    assert autopilot.ensure_router(up=lambda: state["up"], start=start, wait=3, sleep=lambda s: None) == "up"
    assert started == [1]
    assert autopilot.ensure_router(up=lambda: False, start=lambda: None, wait=3, sleep=lambda s: None) == "failed"
