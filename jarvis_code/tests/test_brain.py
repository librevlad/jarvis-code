"""Choosing the brain of a task: aliases, the task's own list, the Modal budget guard, a local model that is off."""
import io
import json
import os
import sys
import urllib.error

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from jarvis_code import conf, db, gitops, orchestrator, planner, project, review, runner  # noqa: E402

GOOD = "def add(a, b):\n    return a + b\n"
TEST = "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n"


@pytest.fixture
def env(tmp_path, monkeypatch):
    prof = tmp_path / "profile"
    for k, v in (("PROFILE", prof), ("DB_PATH", prof / "jc.db"), ("WT_DIR", prof / "wt"), ("LOCK_DIR", prof / "locks")):
        monkeypatch.setattr(conf, k, str(v))
    monkeypatch.setattr(conf, "DEFAULT_MODELS", ["m1", "m2"])
    monkeypatch.setattr(review, "ask", lambda *a, **k: "ВЕРДИКТ: принять\nИСПРАВИТЬ:\nнет\nРИСКИ:\nнет")
    monkeypatch.setattr(planner, "ask", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("нет")))
    con = db.connect(str(prof / "jc.db"))
    project.create(con, "calc", "калькулятор", str(tmp_path / "calc"))
    yield con, db.project(con, "calc"), tmp_path
    con.close()


class Fake:
    def __init__(self):
        self.models = []

    def __call__(self, wt, message, model, title, timeout, on_session=None, e=None):
        self.models.append(model)
        with open(os.path.join(wt, "calc.py"), "w", encoding="utf-8") as f:
            f.write(GOOD)
        return {"session": "s", "text": "ok", "tools": [], "tokens": 1, "rc": 0, "error": "", "timed_out": False,
                "finished": True, "secs": 600.0, "model": model, "quota": False}


def add_task(con, p, **kw):
    project.import_plan(con, p, {"acceptance_files": {"tests/acceptance/test_add.py": TEST},
                                 "tasks": [dict({"key": "add", "title": "сложение", "goal": "add", "files": ["calc.py"],
                                                 "accept": ["tests/acceptance/test_add.py"]}, **kw)]})


def test_aliases_name_the_owner_brains():
    assert conf.resolve_models("heretic, abliterated") == ["modal/gpt-oss-120b", "own/qwen3-coder-30b-abliterated"]
    assert conf.resolve_models(["Big-Pickle", "own/qwen3-4b-abliterated", "big-pickle"]) == \
        ["opencode/big-pickle", "own/qwen3-4b-abliterated"]


def test_task_brain_replaces_the_project_list_and_is_prepared_first(env):
    con, p, _ = env
    add_task(con, p, models=["heretic"])
    seen = []

    def prep(model, e, con_):
        seen.append(model)
        return {"ok": True, "error": "", "quota": False, "wake": 90.0}

    fake = Fake()
    orchestrator.run(con, "calc", executor=fake, log=lambda *_: None, preparer=prep)
    assert fake.models == ["modal/gpt-oss-120b"] and seen == ["modal/gpt-oss-120b"]
    usage = [json.loads(r["data"]) for r in con.execute("select data from event where kind='modal'")]
    assert sum(u["wake"] for u in usage) == 90.0 and sum(u["secs"] for u in usage) == 600.0


def test_brain_not_ready_waits_without_spending_attempts_and_brain_can_be_changed(env):
    con, p, _ = env
    add_task(con, p, models=["abliterated"])

    def off(model, e, con_):
        return {"ok": False, "error": "локальная модель не загружена", "quota": True, "wake": 0.0}

    orchestrator.run(con, "calc", executor=Fake(), log=lambda *_: None, preparer=off)
    t = db.tasks(con, p["id"])[0]
    assert t["state"] == "waiting_quota" and "не загружена" in db.attempts(con, t["id"])[0]["feedback"]
    assert project.set_brain(con, p, ["add"], "big-pickle") == ["add"]
    fake = Fake()
    orchestrator.run(con, "calc", executor=fake, log=lambda *_: None,
                     preparer=lambda *a: {"ok": True, "error": "", "quota": False, "wake": 0.0})
    assert fake.models == ["opencode/big-pickle"] and db.tasks(con, p["id"])[0]["state"] == "accepted"


def test_modal_budget_guard_counts_gpu_time_and_idle_tail(env, monkeypatch, tmp_path):
    con, p, _ = env
    account = {"url": "https://x.modal.run", "monthly_credit_usd": 30, "gpu_usd_per_hour": 2.5,
               "scaledown_minutes": 5, "paid_allowed": False}
    monkeypatch.setattr(conf, "modal_account", lambda: dict(account))
    woke = []
    monkeypatch.setattr(runner, "http_json", lambda url, *a, **k: woke.append(url) or {"status": "ok"})
    assert runner.prepare("modal/gpt-oss-120b", {}, con)["ok"] and woke == ["https://x.modal.run/health"]
    # 12 hours of GPU this month: 30 $ + idle tails → past the 30 $ credit (11 hours would be 29.79 $)
    for _ in range(12):
        db.event(con, "modal", p["id"], secs=3600, wake=0)
    assert runner.modal_spend(con, account) > 30
    woke.clear()
    res = runner.prepare("modal/gpt-oss-120b", {}, con)
    assert not res["ok"] and res["quota"] and "paid_allowed" in res["error"] and not woke     # never woken
    account["paid_allowed"] = True
    assert runner.prepare("modal/gpt-oss-120b", {}, con)["ok"]


def test_modal_without_account_and_local_model_that_is_off(env, monkeypatch):
    con, p, _ = env
    monkeypatch.setattr(conf, "modal_account", lambda: None)
    res = runner.prepare("modal/gpt-oss-120b", {}, con)
    assert not res["ok"] and "account.json" in res["error"]

    def busy(*a, **k):
        raise urllib.error.HTTPError("u", 503, "x", {}, io.BytesIO("загружен профиль Big120".encode()))

    monkeypatch.setattr(runner, "http_json", busy)
    res = runner.prepare("own/qwen3-coder-30b-abliterated", {"SWARM_API_KEY": "k"}, con)
    assert not res["ok"] and res["quota"] and "Big120" in res["error"] and "Start-Qwen" in res["error"]
    assert runner.prepare("opencode/big-pickle", {}, con)["ok"]               # cloud models need no preparing


def test_install_puts_the_command_for_powershell_cmd_and_git_bash(tmp_path):
    from jarvis_code import __main__ as cli
    made = cli.install_commands(str(tmp_path))
    names = sorted(os.path.basename(p) for p in made)
    assert names == ["jarvis-code", "jarvis-code.cmd"]
    cmd = (tmp_path / "jarvis-code.cmd").read_bytes()
    assert b"\r\n" in cmd and b"-m jarvis_code %*" in cmd and conf.ROOT.encode() in cmd
    assert b'set "PYTHONSAFEPATH=1"' in cmd               # a checkout in the current folder does not shadow it
    sh = (tmp_path / "jarvis-code").read_bytes()
    assert sh.startswith(b"#!/bin/sh\n") and b"\r" not in sh and b'-m jarvis_code "$@"' in sh
    assert b"PYTHONSAFEPATH=1" in sh


def test_modal_account_from_config_builds_the_address(tmp_path, monkeypatch):
    f = tmp_path / "account.json"
    f.write_text(json.dumps({"workspace": "someone", "app": "app", "function": "serve", "region": "eu"}), encoding="utf-8")
    monkeypatch.setattr(conf, "MODAL_ACCOUNT", str(f))
    assert conf.modal_account()["url"] == "https://someone--app-serve.eu.modal.run"
    f.write_text(json.dumps({"workspace": "<ваш workspace в Modal>"}), encoding="utf-8")
    assert conf.modal_account() is None                                       # the example is not an account
