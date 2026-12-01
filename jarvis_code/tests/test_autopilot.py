"""The autopilot and the self-update path: a tick decides from facts (network, lock, open tasks, backlog) and calls
`python -m jarvis_code` — here a fake caller records the calls instead."""
import importlib
import json
import time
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

    def spawn(self, args, root):
        """A run started as its own process: a crashing one leaves its traceback in the project log."""
        self.calls.append((args[0], root))
        if root in self.crash:
            with open(args[-1], "a", encoding="utf-8") as f:
                f.write("Traceback (most recent call last):\n  ...\nImportError: boom\n")
        return 4242


def tick(caller, online=True):
    return autopilot.tick(caller, is_online=lambda: online, spawner=getattr(caller, "spawn", None))


def test_offline_tick_touches_nothing(ap):
    caller = Caller()
    assert tick(caller, online=False) == ["offline"]
    assert caller.calls == []


def test_busy_project_is_left_to_its_run(ap):
    con, tmp, live = ap
    make(con, tmp, [ADD])
    Path(conf.LOCK_DIR).mkdir(parents=True, exist_ok=True)
    Path(conf.LOCK_DIR, "demo.lock").write_text(str(os.getpid()), encoding="utf-8")
    caller = Caller()
    assert tick(caller) == ["demo:busy"]
    assert caller.calls == []


def test_open_tasks_run_on_live_code_and_fall_back_to_stable(ap):
    con, tmp, live = ap
    make(con, tmp, [ADD])
    caller = Caller()
    assert tick(caller) == ["demo:run"]
    assert caller.calls == [("run", live)]
    broken = Caller(crash={live})                        # a bad self-change: the queue goes on with stable code
    tick(broken)                                         # the run crashes in its own process, after the tick
    tick(broken)                                         # the next tick sees the traceback and runs stable code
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
    assert tick(caller) == ["demo:planned", "demo:run"]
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
        assert tick(caller) == ["demo:plan_failed"]
    assert (d / "failed" / "001-hard.md").exists()
    assert tick(caller) == ["demo:idle"]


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
    assert tick(caller) == ["demo:control_crashed", "demo:run"]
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
    assert tick(caller) == ["demo:control", "demo:idle"]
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


def test_new_code_that_does_not_start_is_rolled_back(env):
    """Self-update with rollback: the base goes back to the previous commit, the task's merge is reverted on the
    integration branch, the task goes to the review with the reason; the next good task is promoted as usual."""
    con, tmp = env
    p = make(con, tmp, [ADD], merge="auto")
    before = gitops.head(p["path"])
    cfg = conf.load_project_config(p["path"], p["name"])
    checks = []

    def broken(path, name):
        checks.append(path)
        return "python -c: код 1: ImportError: cannot import name 'x'"
    orchestrator.attempt(con, p, cfg, db.tasks(con, p["id"])[0], executor=Fake({"calc.py": GOOD_ADD}),
                         log=lambda *_: None)
    assert orchestrator.promote(con, p, cfg, log=lambda *_: None, check=broken) == ""
    assert checks == [p["path"]]
    assert gitops.head(p["path"]) == before and not Path(p["path"], "calc.py").exists()
    row = db.tasks(con, p["id"])[0]
    assert row["state"] == "needs_owner" and "откат" in row["why"] and "ImportError" in row["why"]
    integ = os.path.join(conf.WT_DIR, "demo", "_integration")
    assert "add" not in gitops.merged_keys(integ) and not Path(integ, "calc.py").exists()
    ev = con.execute("select data from event where kind='rollback'").fetchone()
    assert json.loads(ev["data"])["tasks"] == ["add"]
    assert orchestrator.promote(con, p, cfg, log=lambda *_: None, check=lambda path, name: "") != ""
    main = json.loads(con.execute("select data from event where kind='main' order by id desc").fetchone()["data"])
    assert main["prev"] == before and main["check"] == "ok"


def test_an_owners_commit_during_the_run_does_not_hold_back_the_accepted_task(env):
    """1.12.2026: the architect committed to the base while a run worked; the run's next accepted task could not be
    fast-forwarded and waited for the next run. Now the base comes into the integration branch first: both are in
    the base at once."""
    con, tmp = env
    p = make(con, tmp, [ADD], merge="auto")
    cfg = conf.load_project_config(p["path"], p["name"])
    orchestrator.attempt(con, p, cfg, db.tasks(con, p["id"])[0], executor=Fake({"calc.py": GOOD_ADD}),
                         log=lambda *_: None)
    Path(p["path"], "NOTES.md").write_text("правка владельца\n", encoding="utf-8")
    gitops.git(["add", "NOTES.md"], p["path"])
    gitops.git(["commit", "-q", "-m", "правка владельца во время работы"], p["path"])
    owner = gitops.head(p["path"])
    lines = []
    commit = orchestrator.promote(con, p, cfg, log=lines.append, check=lambda path, name: "")
    assert commit and gitops.head(p["path"]) == commit
    assert Path(p["path"], "calc.py").exists() and Path(p["path"], "NOTES.md").exists()
    import subprocess
    assert subprocess.run(["git", "merge-base", "--is-ancestor", owner, commit], cwd=p["path"]).returncode == 0
    assert any("взяты новые коммиты" in line for line in lines)


def test_a_router_that_dies_mid_attempt_does_not_spend_the_attempt(env):
    """30.11, asked by the owner: the router goes down while an executor works — half a change, a connection
    error; the attempt does not count and the task waits for the next tick instead of going to the owner."""
    from jarvis_code import runner
    con, tmp = env
    p = make(con, tmp, [ADD])
    res_err = '{"name":"UnknownError","data":{"message":"Unable to connect. Is the computer able to access the url?"}}'
    assert any(w in res_err.lower() for w in runner.NET_WORDS)

    def dying(wt, *a, **k):
        Path(wt, "calc.py").write_text("def add(a, b):\n    return a +", encoding="utf-8")    # half written
        return {"session": "s", "text": "", "tools": [], "tokens": 5, "rc": 1, "error": res_err, "timed_out": False,
                "finished": False, "secs": 1.0, "model": "m1", "quota": True}
    cfg = conf.load_project_config(p["path"], p["name"])
    assert orchestrator.attempt(con, p, cfg, db.tasks(con, p["id"])[0], executor=dying, log=lambda *_: None) == "quota"
    a = db.attempts(con, db.tasks(con, p["id"])[0]["id"])[-1]
    assert a["outcome"] == "quota"
    assert db.tasks(con, p["id"])[0]["state"] in ("rework", "waiting_quota")


def test_a_crlf_checkout_of_the_owner_is_not_taken_for_edits(env):
    """30.11: jc-proof was cloned with the owner's core.autocrlf=true (CRLF files); with autocrlf forced off, git
    re-reading those files saw every one as edited and the promotion was refused. The owner's checkout keeps its
    own setting."""
    con, tmp = env
    p = make(con, tmp, [ADD], merge="auto")
    repo = p["path"]
    gitops.git(["config", "core.autocrlf", "true"], repo)
    files = gitops.git(["ls-files"], repo).split()
    for rel in files:
        os.remove(os.path.join(repo, rel))
    import subprocess
    subprocess.run(["git", "checkout", "--", "."], cwd=repo, check=True, capture_output=True)   # as the owner's clone: CRLF
    assert b"\r\n" in Path(repo, "AGENTS.md").read_bytes()
    later = time.time() + 5
    for rel in files:                                             # git has to read the files again, as it does
        os.utime(os.path.join(repo, rel), (later, later))
    assert gitops.git(["status", "--porcelain", "--untracked-files=no"], repo, own=True).strip() == ""
    assert gitops.git(["status", "--porcelain", "--untracked-files=no"], repo).strip() != ""   # the old view
    orchestrator.run(con, "demo", executor=Fake({"calc.py": GOOD_ADD}), log=lambda *_: None)
    ev = con.execute("select data from event where kind='main'").fetchall()
    assert ev, "the accepted task must reach the base branch"


def test_a_task_whose_remaining_models_answer_quota_waits_instead_of_spinning(env):
    """30.11: no_orphan_acceptance went round 300+ times — the swarm had spent its share on the task, Big Pickle and
    DeepSeek kept answering quota, and "all models answered quota" never held because the swarm was not asked."""
    con, tmp = env
    p = make(con, tmp, [ADD])
    cfg = conf.load_project_config(p["path"], p["name"])
    cfg["review"] = "off"
    tid = db.tasks(con, p["id"])[0]["id"]
    for n in (1, 2):                                          # m3 spends its share (per_model 2) on rejections
        con.execute("insert into attempt(task_id, n, model, branch, worktree, base_commit, started, finished, outcome) "
                    "values (?,?,'m3','b','w','c','s','f','rejected')", (tid, n))
    quota = {"error": "429 Free usage limit reached", "quota": True}
    calls = []

    def spent(wt, *a, **k):
        calls.append(a[1])
        return {"session": "", "text": "", "tools": [], "tokens": 0, "rc": 1, "timed_out": False, "finished": False,
                "secs": 0.1, **quota}
    for _ in range(4):
        row = db.task_row(con, tid)
        if row["state"] not in ("ready", "rework"):
            break
        orchestrator.attempt(con, p, cfg, row, executor=spent, log=lambda *_: None)
    assert db.task_row(con, tid)["state"] == "waiting_quota"
    assert calls == ["m1", "m2"]                              # one round of the models left, then it waits


def test_the_stable_copy_follows_the_single_line_with_a_delay_and_a_start_check(env, tmp_path):
    """Owner, 1.12.2026: the single line of JARVIS Code is jc-self; what runs it runs from a stable copy that
    follows it: a head that stayed for STABLE_AGE goes there if it starts, otherwise the copy stays where it was."""
    con, tmp = env
    src = str(tmp_path / "jc-self")
    gitops.git(["init", "-q", "-b", "main", src], str(tmp_path))
    Path(src, "a.py").write_text("v = 1\n", encoding="utf-8")
    gitops.git(["add", "-A"], src)
    gitops.git(["commit", "-q", "-m", "one"], src)
    stable = str(tmp_path / "jc-stable")
    gitops.git(["worktree", "add", "-q", "--detach", stable, "HEAD"], src)
    Path(conf.PROFILE).mkdir(parents=True, exist_ok=True)
    Path(conf.PROFILE, "autopilot.json").write_text(json.dumps({"projects": {}, "stable": {
        "path": stable, "source": src, "project": "jc-self"}}), encoding="utf-8")
    assert autopilot.advance_stable(check=lambda p, n: "", now=1000.0) == "same"
    Path(src, "a.py").write_text("v = 2\n", encoding="utf-8")
    gitops.git(["commit", "-q", "-am", "two"], src)
    two = gitops.head(src)
    assert autopilot.advance_stable(check=lambda p, n: "", now=1000.0) == "waiting"        # just seen
    assert autopilot.advance_stable(check=lambda p, n: "", now=1000.0 + 60) == "waiting"   # not long enough
    assert autopilot.advance_stable(check=lambda p, n: "", now=1000.0 + autopilot.STABLE_AGE + 1) == "advanced"
    assert gitops.head(stable) == two
    Path(src, "a.py").write_text("v = (\n", encoding="utf-8")
    gitops.git(["commit", "-q", "-am", "broken"], src)
    autopilot.advance_stable(check=lambda p, n: "", now=5000.0)
    assert autopilot.advance_stable(check=lambda p, n: "SyntaxError", now=5000.0 + autopilot.STABLE_AGE + 1) == \
        "rolled_back"
    assert gitops.head(stable) == two                                                      # stays on what works
    assert autopilot.advance_stable(check=lambda p, n: "", now=9999999.0) == "bad"         # not retried
