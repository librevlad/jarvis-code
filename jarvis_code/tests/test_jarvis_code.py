"""JARVIS Code without OpenCode: a fake executor writes files, the real git, gates and SQLite do the rest."""
import json
import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from jarvis_code import __main__ as cli, conf, db, gates, gitops, orchestrator, planner, project, review  # noqa: E402

ACCEPT_VERDICT = "ВЕРДИКТ: принять\nИСПРАВИТЬ:\nнет\nРИСКИ:\nнет\n"

ACCEPT = {
    "tests/acceptance/test_add.py": "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n",
    "tests/acceptance/test_mul.py": "from calc import mul\n\n\ndef test_mul():\n    assert mul(2, 3) == 6\n",
}
GOOD_ADD = "def add(a, b):\n    return a + b\n"

import copy
GOOD_MUL = "def add(a, b):\n    return a + b\n\n\ndef mul(a, b):\n    return a * b\n"
BAD_ADD = "def add(a, b):\n    return a - b\n"


@pytest.fixture
def env(tmp_path, monkeypatch):
    prof = tmp_path / "profile"
    monkeypatch.setattr(conf, "PROFILE", str(prof))
    monkeypatch.setattr(conf, "DB_PATH", str(prof / "jc.db"))
    monkeypatch.setattr(conf, "WT_DIR", str(prof / "wt"))
    monkeypatch.setattr(conf, "LOCK_DIR", str(prof / "locks"))
    monkeypatch.setattr(conf, "DEFAULT_MODELS", ["m1", "m2", "m3"])
    monkeypatch.setattr(conf, "DEFAULT_REVIEWERS", ["r1/x", "r2/y"])
    # no real router or OpenCode in tests: by default every second opinion says "принять"
    monkeypatch.setattr(review, "ask", lambda *a, **k: ACCEPT_VERDICT)

    def no_planner(*a, **k):                    # and no planner: a stuck task stays with the owner here
        raise RuntimeError("нет планировщика в тестах")

    monkeypatch.setattr(planner, "ask", no_planner)
    con = db.connect(str(prof / "jc.db"))
    yield con, tmp_path
    con.close()


def make(con, tmp_path, tasks, merge="owner", accept=None):
    p = project.create(con, "demo", "калькулятор", str(tmp_path / "demo"), merge)
    row = db.project(con, "demo")
    if accept is None:                              # the plan carries the acceptance tests of its own tasks
        wanted = {a for t in tasks for a in t.get("accept", [])}
        accept = {k: v for k, v in ACCEPT.items() if k in wanted}
    project.import_plan(con, row, {"acceptance_files": accept, "tasks": tasks})
    return db.project(con, "demo")


ADD = {"key": "add", "title": "сложение", "goal": "add(a, b)", "files": ["calc.py"],
       "accept": ["tests/acceptance/test_add.py"]}
MUL = {"key": "mul", "title": "умножение", "goal": "mul(a, b)", "files": ["calc.py"],
       "accept": ["tests/acceptance/test_mul.py"], "depends": ["add"]}


class Fake:
    """Writes the given files into the worktree; records which models were asked."""

    def __init__(self, *plans):
        self.plans = list(plans)
        self.models = []

    def __call__(self, wt, message, model, title, timeout, on_session=None, e=None):
        self.models.append(model)
        assert os.path.exists(os.path.join(wt, ".jc", "TASK.md"))
        if on_session:
            on_session(f"ses_{len(self.models)}")
        plan = self.plans.pop(0) if len(self.plans) > 1 else self.plans[0]
        res = {"session": f"ses_{len(self.models)}", "text": "СДЕЛАНО: ок", "tools": [], "tokens": 10, "rc": 0,
               "error": "", "timed_out": False, "finished": True, "secs": 0.1, "model": model, "quota": False}
        if isinstance(plan, dict) and "error" in plan:
            res.update(error=plan["error"], quota=plan.get("quota", False), finished=False)
            return res
        for rel, text in (plan or {}).items():
            full = rel if os.path.isabs(rel) else os.path.join(wt, *rel.split("/"))
            os.makedirs(os.path.dirname(full), exist_ok=True)
            if isinstance(text, bytes):                 # exact bytes for journals whose line endings matter
                with open(full, "wb") as f:
                    f.write(text)
            else:
                with open(full, "w", encoding="utf-8") as f:
                    f.write(text)
        return res


def states(con, name="demo"):
    p = db.project(con, name)
    return {t["key"]: t["state"] for t in db.tasks(con, p["id"])}


def test_happy_path_merges_into_integration_and_waits_for_owner(env):
    con, tmp = env
    p = make(con, tmp, [ADD, MUL])
    fake = Fake({"calc.py": GOOD_ADD}, {"calc.py": GOOD_MUL})
    s = orchestrator.run(con, "demo", executor=fake, log=lambda *_: None)
    assert s["all_accepted"] and states(con) == {"add": "accepted", "mul": "accepted"}
    integ = os.path.join(conf.WT_DIR, "demo", "_integration")
    assert gitops.merged_keys(integ) == {"add", "mul"}
    # owner mode: his main branch is untouched until he says so
    assert not os.path.exists(os.path.join(p["path"], "calc.py"))
    orchestrator.accept(con, "demo")
    assert os.path.exists(os.path.join(p["path"], "calc.py"))
    # attempt worktrees are gone, only the integration one stays
    assert sorted(os.listdir(os.path.join(conf.WT_DIR, "demo"))) == ["_integration"]


def test_auto_mode_moves_main_itself(env):
    con, tmp = env
    p = make(con, tmp, [ADD], merge="auto", accept={"tests/acceptance/test_add.py": ACCEPT["tests/acceptance/test_add.py"]})
    orchestrator.run(con, "demo", executor=Fake({"calc.py": GOOD_ADD}), log=lambda *_: None)
    assert os.path.exists(os.path.join(p["path"], "calc.py"))


def test_changed_acceptance_test_is_rejected_whatever_the_tests_say(env):
    con, tmp = env
    make(con, tmp, [dict(ADD, budget=1)])
    cheat = {"calc.py": BAD_ADD, "tests/acceptance/test_add.py": "def test_add():\n    assert True\n"}
    orchestrator.run(con, "demo", executor=Fake(cheat), log=lambda *_: None)
    assert states(con)["add"] == "needs_owner"
    a = db.attempts(con, db.tasks(con, db.project(con, "demo")["id"])[0]["id"])[0]
    assert "защищённый" in a["feedback"] and a["outcome"] == "rejected"


def test_out_of_scope_file_secret_and_dependency_are_caught(env):
    con, tmp = env
    make(con, tmp, [dict(ADD, budget=1)])
    plan = {"calc.py": GOOD_ADD + 'API_KEY = "sk-abcdefghijklmnopqrstuvwxyz123456"\n', "extra.py": "x = 1\n",
            "requirements.txt": "requests\n"}
    orchestrator.run(con, "demo", executor=Fake(plan), log=lambda *_: None)
    fb = db.attempts(con, db.tasks(con, db.project(con, "demo")["id"])[0]["id"])[0]["feedback"]
    assert "вне задачи: extra.py" in fb and "ключ или пароль" in fb and "зависимости" in fb


def test_write_into_owner_checkout_is_caught(env):
    con, tmp = env
    p = make(con, tmp, [dict(ADD, budget=1)])
    stray = os.path.join(p["path"], "stray.txt")
    orchestrator.run(con, "demo", executor=Fake({"calc.py": GOOD_ADD, stray: "oops"}), log=lambda *_: None)
    fb = db.attempts(con, db.tasks(con, db.project(con, "demo")["id"])[0]["id"])[0]["feedback"]
    assert "папка проекта владельца" in fb


def test_ladder_switches_models_and_hands_over_after_budget(env):
    con, tmp = env
    make(con, tmp, [ADD])
    fake = Fake({"calc.py": BAD_ADD})
    orchestrator.run(con, "demo", executor=fake, log=lambda *_: None)
    # task budget 4, two attempts per model: same model with feedback, then the next one
    assert fake.models == ["m1", "m1", "m2", "m2"]
    t = db.tasks(con, db.project(con, "demo")["id"])[0]
    assert t["state"] == "needs_owner" and "после 4 попыток" in t["why"]
    assert all(a["feedback"] for a in db.attempts(con, t["id"]))   # every refusal says why, for the next attempt


def test_second_attempt_sees_why_the_first_failed(env, monkeypatch):
    con, tmp = env
    make(con, tmp, [ADD])
    seen = []

    class Peek(Fake):
        def __call__(self, wt, *a, **k):
            with open(os.path.join(wt, ".jc", "TASK.md"), encoding="utf-8") as f:
                seen.append(f.read())
            return super().__call__(wt, *a, **k)

    orchestrator.run(con, "demo", executor=Peek({"calc.py": BAD_ADD}, {"calc.py": GOOD_ADD}), log=lambda *_: None)
    assert states(con)["add"] == "accepted"
    assert "Прошлые попытки" not in seen[0] and "тесты не прошли" in seen[1]


def test_quota_errors_do_not_burn_the_budget_and_park_the_task(env):
    con, tmp = env
    make(con, tmp, [ADD])
    fake = Fake({"error": "429 Too Many Requests", "quota": True})
    orchestrator.run(con, "demo", executor=fake, log=lambda *_: None)
    assert fake.models == ["m1", "m2", "m3"] and states(con)["add"] == "waiting_quota"
    # a new run tries again: quotas may be back
    orchestrator.run(con, "demo", executor=Fake({"calc.py": GOOD_ADD}), log=lambda *_: None)
    assert states(con)["add"] == "accepted"


def test_dependent_task_waits_for_its_dependency(env):
    con, tmp = env
    make(con, tmp, [dict(ADD, budget=1), MUL])
    orchestrator.run(con, "demo", executor=Fake({"calc.py": BAD_ADD}), log=lambda *_: None)
    assert states(con) == {"add": "needs_owner", "mul": "ready"}


def test_recovery_closes_a_cut_attempt_and_finds_a_merge_made_before_the_crash(env):
    con, tmp = env
    p = make(con, tmp, [ADD, MUL])
    t_add, t_mul = db.tasks(con, p["id"])
    integ = gitops.ensure_integration(p["path"], p["base"], p["integration"], project.wt_root("demo"))
    # 1) "add" was merged, then the process died before writing the state
    wt = os.path.join(project.wt_root("demo"), "add-1")
    base = gitops.new_worktree(p["path"], p["integration"], wt, "jc/add-1")
    with open(os.path.join(wt, "calc.py"), "w", encoding="utf-8") as f:
        f.write(GOOD_ADD)
    gitops.commit_all(wt, "x")
    gitops.merge(integ, "jc/add-1", "jc: принято add (попытка 1, m1)")
    con.execute("insert into attempt(task_id, n, model, branch, worktree, base_commit, started) values (?,?,?,?,?,?,?)",
                (t_add["id"], 1, "m1", "jc/add-1", wt, base, conf.now()))
    db.set_state(con, t_add["id"], "verifying")
    # 2) "mul" was cut in the middle of the executor's work
    wt2 = os.path.join(project.wt_root("demo"), "mul-1")
    base2 = gitops.new_worktree(p["path"], p["integration"], wt2, "jc/mul-1")
    con.execute("insert into attempt(task_id, n, model, branch, worktree, base_commit, started) values (?,?,?,?,?,?,?)",
                (t_mul["id"], 1, "m1", "jc/mul-1", wt2, base2, conf.now()))
    db.set_state(con, t_mul["id"], "running")
    notes = orchestrator.recover(con, p, None, log=lambda *_: None)
    assert states(con) == {"add": "accepted", "mul": "ready"} and not os.path.exists(wt2) and len(notes) == 3
    fake = Fake({"calc.py": GOOD_MUL})
    orchestrator.run(con, "demo", executor=fake, log=lambda *_: None)
    assert states(con)["mul"] == "accepted" and fake.models == ["m1"]
    # the cut attempt did not count: the next attempt is number 2 and it was the first that counts
    att = db.attempts(con, t_mul["id"])
    assert [a["outcome"] for a in att] == ["interrupted", "accepted"]


def test_existing_shared_repo_keeps_settings_in_profile_and_tolerates_other_sessions(env):
    con, tmp = env
    repo = tmp / "shared"
    repo.mkdir()
    gitops.git(["init", "-q", "-b", "work"], str(repo))
    (repo / "README.md").write_text("x", encoding="utf-8")
    gitops.git(["add", "-A"], str(repo))
    gitops.git(["commit", "-q", "-m", "init"], str(repo))
    p = project.init_existing(con, "shared", str(repo), test=None, shared=True)
    assert p["base"] == "work" and not (repo / conf.PROJECT_FILE).exists()
    assert os.path.exists(conf.profile_config_path("shared"))
    row = db.project(con, "shared")
    project.import_plan(con, row, {"acceptance_files": {"tests/acceptance/test_add.py": ACCEPT["tests/acceptance/test_add.py"]},
                                   "tasks": [dict(ADD, budget=1)]})
    other_session = str(repo / "someone_elses_work.txt")       # another session writes there at the same time
    orchestrator.run(con, "shared", executor=Fake({"calc.py": GOOD_ADD, other_session: "x"}), log=lambda *_: None)
    assert states(con, "shared")["add"] == "accepted"
    # another session's uncommitted edit of an unrelated tracked file does not block the owner's accept
    (repo / "README.md").write_text("чужая несохранённая правка", encoding="utf-8")
    orchestrator.accept(con, "shared")
    assert (repo / "calc.py").exists() and (repo / "README.md").read_text(encoding="utf-8") == "чужая несохранённая правка"


def test_owners_new_commits_reach_integration_and_accept_still_fast_forwards(env):
    con, tmp = env
    p = make(con, tmp, [ADD, dict(MUL, depends=[])])
    orchestrator.run(con, "demo", executor=Fake({"calc.py": GOOD_ADD}), only="add", log=lambda *_: None)
    orchestrator.accept(con, "demo")
    # the owner commits on his branch after the first accept
    with open(os.path.join(p["path"], "NOTES.md"), "w", encoding="utf-8") as f:
        f.write("заметка владельца\n")
    gitops.git(["add", "-A"], p["path"])
    gitops.git(["commit", "-q", "-m", "owner"], p["path"])
    orchestrator.run(con, "demo", executor=Fake({"calc.py": GOOD_MUL}), log=lambda *_: None)
    integ = os.path.join(conf.WT_DIR, "demo", "_integration")
    assert os.path.exists(os.path.join(integ, "NOTES.md"))              # the attempt was built on fresh code
    orchestrator.accept(con, "demo")                                    # and the fast-forward is possible again
    assert os.path.exists(os.path.join(p["path"], "calc.py")) and "mul" in open(os.path.join(p["path"], "calc.py"),
                                                                                 encoding="utf-8").read()


def test_shared_accept_stops_untouched_when_it_would_overwrite_someones_edit(env):
    con, tmp = env
    repo = tmp / "shared2"
    repo.mkdir()
    gitops.git(["init", "-q", "-b", "work"], str(repo))
    (repo / "calc.py").write_text("# старое\n", encoding="utf-8")
    gitops.git(["add", "-A"], str(repo))
    gitops.git(["commit", "-q", "-m", "init"], str(repo))
    project.init_existing(con, "shared2", str(repo), shared=True)
    project.import_plan(con, db.project(con, "shared2"),
                        {"acceptance_files": {"tests/acceptance/test_add.py": ACCEPT["tests/acceptance/test_add.py"]},
                         "tasks": [dict(ADD, budget=1)]})
    orchestrator.run(con, "shared2", executor=Fake({"calc.py": GOOD_ADD}), log=lambda *_: None)
    (repo / "calc.py").write_text("# чужая правка того же файла\n", encoding="utf-8")
    before = gitops.head(str(repo))
    with pytest.raises(gitops.GitError, match="ничего не изменено"):
        orchestrator.accept(con, "shared2")
    assert gitops.head(str(repo)) == before
    assert (repo / "calc.py").read_text(encoding="utf-8") == "# чужая правка того же файла\n"


FAKE_OC = r'''
import json, sys
sid = "ses_fake123"
print(json.dumps({"type": "step_start", "sessionID": sid, "part": {}}), flush=True)
for i in range(3000):          # ~0.5 MB: more than a pipe buffer holds
    print(json.dumps({"type": "tool_use", "sessionID": sid, "part": {"tool": "read", "pad": "x" * 150}}))
print(json.dumps({"type": "text", "sessionID": sid, "part": {"text": "СДЕЛАНО: ок"}}))
print(json.dumps({"type": "step_finish", "sessionID": sid, "part": {"reason": "stop", "tokens": {"input": 5, "output": 2}}}))
'''


def test_runner_drains_a_big_stream_and_reports_the_session_in_the_callers_thread(env, monkeypatch, tmp_path):
    from jarvis_code import runner
    script = tmp_path / "fake_oc.py"
    script.write_text(FAKE_OC, encoding="utf-8")
    bat = tmp_path / "fake_oc.bat"
    bat.write_text(f'@"{sys.executable}" "{script}" %*\n', encoding="utf-8")
    monkeypatch.setattr(conf, "OPENCODE", str(bat))
    con, _ = env
    con.execute("create table seen(sid text)")

    def on_session(sid):                     # sqlite refuses calls from another thread: this proves the thread
        con.execute("insert into seen values (?)", (sid,))

    res = runner.execute(str(tmp_path), "m", "model/x", "t", timeout=120, on_session=on_session, e=dict(os.environ))
    assert res["finished"] and not res["error"] and res["session"] == "ses_fake123"
    assert len(res["tools"]) == 3000 and res["text"] == "СДЕЛАНО: ок"
    assert con.execute("select sid from seen").fetchall()[0][0] == "ses_fake123"


def test_second_opinion_sends_the_task_back_with_its_list(env):
    con, tmp = env
    make(con, tmp, [ADD])
    answers = iter(["ВЕРДИКТ: исправить\nИСПРАВИТЬ:\n1) calc.py:2 — add не проверяет типы — добавить проверку\nРИСКИ:\nнет",
                    ACCEPT_VERDICT])
    asked = []

    def asker(model, prompt, wt, timeout, e, privacy):
        asked.append((model, prompt))
        return next(answers)

    seen = []

    class Peek(Fake):
        def __call__(self, wt, *a, **k):
            with open(os.path.join(wt, ".jc", "TASK.md"), encoding="utf-8") as f:
                seen.append(f.read())
            return super().__call__(wt, *a, **k)

    orchestrator.run(con, "demo", executor=Peek({"calc.py": GOOD_ADD}), log=lambda *_: None, reviewer=asker)
    assert states(con)["add"] == "accepted"
    assert "add не проверяет типы" in seen[1]                 # the reviewer's point reached the next attempt
    assert asked[0][0] == "r1/x" and "```diff" in asked[0][1] and "test_add" in asked[0][1]
    t = db.tasks(con, db.project(con, "demo")["id"])[0]
    assert [a["outcome"] for a in db.attempts(con, t["id"])] == ["rejected", "accepted"]


def test_second_opinion_reasks_then_falls_back_and_never_blocks_in_best_effort(env):
    con, tmp = env
    make(con, tmp, [ADD])
    asked = []

    def asker(model, *a):
        asked.append(model)
        if model == "r1/x":
            return "Всё хорошо, мне нравится."                # not in the format, twice
        raise OSError("router down")

    orchestrator.run(con, "demo", executor=Fake({"calc.py": GOOD_ADD}), log=lambda *_: None, reviewer=asker)
    assert asked == ["r1/x", "r1/x", "r2/y"] and states(con)["add"] == "accepted"
    ev = con.execute("select data from event where kind='review'").fetchone()["data"]
    assert '"verdict": null' in ev and "router down" in ev


def test_required_second_opinion_waits_without_burning_attempts(env):
    con, tmp = env
    p = make(con, tmp, [ADD])
    with open(os.path.join(p["path"], conf.PROJECT_FILE), encoding="utf-8") as f:
        cfg = __import__("json").load(f)
    cfg["review"] = "required"
    with open(os.path.join(p["path"], conf.PROJECT_FILE), "w", encoding="utf-8") as f:
        __import__("json").dump(cfg, f)

    def down(*a):
        raise OSError("router down")

    orchestrator.run(con, "demo", executor=Fake({"calc.py": GOOD_ADD}), log=lambda *_: None, reviewer=down)
    t = db.tasks(con, p["id"])[0]
    assert t["state"] == "waiting_quota" and len(db.finished_attempts(con, t["id"])) == 1
    orchestrator.run(con, "demo", executor=Fake({"calc.py": GOOD_ADD}), log=lambda *_: None)   # reviewer back
    assert states(con)["add"] == "accepted"


def test_review_parse_and_candidates():
    v = review.parse("**ВЕРДИКТ:** исправить\nИСПРАВИТЬ:\n1) a.py:3 — ошибка — так\n2. b.py — ещё\nРИСКИ:\n- медленно\n")
    assert v["verdict"] == "fix" and len(v["fixes"]) == 2 and v["risks"] == ["медленно"]
    assert review.parse("ВЕРДИКТ: исправить\nИСПРАВИТЬ:\nнет\n")["verdict"] is None    # no concrete item — unusable
    assert review.parse(ACCEPT_VERDICT) == {"verdict": "accept", "fixes": [], "risks": []}
    assert review.parse("просто текст")["verdict"] is None
    assert review.candidates(["swarm/smart", "opencode/a", "opencode/big-pickle"], "opencode/big-pickle") == \
        ["swarm/smart", "opencode/a"]
    assert review.candidates(["swarm/smart", "opencode/a"], "swarm/fast") == ["opencode/a", "swarm/smart"]
    assert review.candidates(["swarm/smart", "opencode/a", "codex"], "swarm/smart") == ["opencode/a", "codex"]
    assert review.candidates(["codex", "swarm/smart", "opencode/a"], "opencode/big-pickle") == \
        ["swarm/smart", "opencode/a", "codex"]


def test_codex_is_last_reserve_and_not_used_after_a_successful_review(env):
    con, tmp = env
    make(con, tmp, [ADD])
    asked = []

    def asker(model, *a):
        asked.append(model)
        return ACCEPT_VERDICT

    cfg = __import__("json").load(open(os.path.join(tmp / "demo", conf.PROJECT_FILE), encoding="utf-8"))
    cfg["reviewers"] = ["r1/x", "codex"]
    with open(os.path.join(tmp / "demo", conf.PROJECT_FILE), "w", encoding="utf-8") as f:
        __import__("json").dump(cfg, f)

    orchestrator.run(con, "demo", executor=Fake({"calc.py": GOOD_ADD}), log=lambda *_: None, reviewer=asker)
    assert asked == ["r1/x"] and states(con)["add"] == "accepted"


def test_explicit_reviewers_without_codex_do_not_add_it(env):
    con, tmp = env
    make(con, tmp, [ADD])
    asked = []

    def asker(model, *a):
        asked.append(model)
        raise RuntimeError("429")

    cfg = __import__("json").load(open(os.path.join(tmp / "demo", conf.PROJECT_FILE), encoding="utf-8"))
    cfg["reviewers"] = ["r1/x", "r2/y"]
    with open(os.path.join(tmp / "demo", conf.PROJECT_FILE), "w", encoding="utf-8") as f:
        __import__("json").dump(cfg, f)

    orchestrator.run(con, "demo", executor=Fake({"calc.py": GOOD_ADD}), log=lambda *_: None, reviewer=asker)
    assert asked == ["r1/x", "r2/y"] and "codex" not in asked


def test_codex_runner_passes_read_only_profile_arguments_to_a_fake_process(tmp_path, monkeypatch):
    from jarvis_code import procs
    profile = tmp_path / "profile"
    monkeypatch.setattr(conf, "PROFILE", str(profile))
    monkeypatch.setattr(review.shutil, "which", lambda name: str(tmp_path / "codex.cmd"))
    (tmp_path / "codex.cmd").write_text("", encoding="utf-8")
    commands = []

    class FakeProc:
        pid = 123
        returncode = 0

        def wait(self, timeout):
            assert timeout == 42
            out = re.search(r'-o "([^"]+)"', commands[-1][0]).group(1)
            with open(out, "w", encoding="utf-8") as f:
                f.write(ACCEPT_VERDICT)

    def popen(command, **kwargs):
        commands.append((command, kwargs))
        return FakeProc()

    monkeypatch.setattr(review.procs, "popen", popen)
    monkeypatch.setattr(review.procs, "kill_tree", lambda pid: (_ for _ in ()).throw(AssertionError("kill_tree")))
    assert review.ask_codex("inspect", str(tmp_path / "worktree"), 42) == ACCEPT_VERDICT
    assert len(commands) == 1
    command, kwargs = commands[0]
    assert "exec -p jarvis" in command and "--ephemeral" in command and "-s read-only" in command
    assert "--color never" in command and f'-C "{tmp_path / "worktree"}"' in command and "-o " in command
    assert kwargs["stdin"] == subprocess.DEVNULL
    codex_dirs = list((profile / "tmp").glob("codex-*")) if (profile / "tmp").exists() else []
    assert codex_dirs == []


def test_journal_is_append_only(env):
    con, tmp = env
    make(con, tmp, [ADD])
    with pytest.raises(sqlite3.DatabaseError):
        con.execute("update event set kind='x'")
    with pytest.raises(sqlite3.DatabaseError):
        con.execute("delete from event")


def test_changes_reads_full_base_and_head_even_with_default_quotepath(tmp_path):
    wt = tmp_path / "repo"                             # no core.quotePath override: git quotes Cyrillic paths
    wt.mkdir()
    gitops.git(["init", "-q", "-b", "main"], str(wt))
    cyr = "docs/journal/Отчёты недели.md"
    before = {cyr: "old\n", "docs/journal/empty.md": "", "docs/journal/gone.md": "text\n",
              "notes/HANDOFF.md": "one\n"}
    after = {cyr: "old\nmore\n", "docs/journal/new.md": "fresh\n", "notes/HANDOFF.md": "one\ntwo\n"}
    for rel, text in before.items():
        p = wt / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(text.encode("utf-8"))
    gitops.git(["add", "-A"], str(wt))
    gitops.git(["commit", "-q", "-m", "base"], str(wt))
    base = gitops.head(str(wt))
    for rel in before:
        if rel not in after:
            (wt / rel).unlink()
    for rel, text in after.items():
        p = wt / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(text.encode("utf-8"))
    gitops.git(["add", "-A"], str(wt))
    gitops.git(["commit", "-q", "-m", "change"], str(wt))
    ch = gitops.changes(str(wt), base)
    assert set(ch) >= {"files", "lines", "added", "content"}
    assert cyr in {f["path"] for f in ch["files"]}
    assert ch["content"][cyr] == {"base": "old\n", "head": "old\nmore\n"}
    assert ch["content"]["docs/journal/empty.md"] == {"base": "", "head": None}
    assert ch["content"]["docs/journal/gone.md"] == {"base": "text\n", "head": None}
    assert ch["content"]["docs/journal/new.md"] == {"base": None, "head": "fresh\n"}
    assert "more" in ch["added"][cyr]


def test_g0_append_only_line_rules_and_switches():
    name = "docs/journal/a.md"
    task = {"files": [name], "accept": []}

    def problems(base, head, patterns=conf.DEFAULT_APPEND_ONLY):
        ch = {"files": [{"status": "M", "path": name}], "lines": 2, "added": {},
              "content": {name: {"base": base, "head": head}}}
        return gates.g0(task, {"limits": {"files": 8, "lines": 400}, "append_only": patterns}, ch, "", "")

    assert gates.journal_appended("one\n", "one\ntwo\n")
    assert gates.journal_appended("", "first\n")
    assert not gates.journal_appended("one", "one\ntwo\n")          # the old line ended differently
    assert not gates.journal_appended("one\r\n", "one\nmore\n")     # CRLF turned into LF
    assert not gates.journal_appended("one\ntwo\n", "two\none\n")   # a permutation
    assert not gates.journal_appended("one\ntwo\n", "one\nadded\ntwo\n")
    assert problems("one\n", "one\ntwo\n") == []
    assert problems(None, "first\n") == []                          # a new journal is allowed
    assert problems("one\n", "two\n") == ["журнал переписан задним числом: " + name]
    assert problems("one\n", "two\n", []) == []                     # [] turns the gate off


def test_append_only_journal_can_be_appended_by_an_attempt(env):
    con, tmp = env
    name = "docs/journal/history.md"
    p = make(con, tmp, [dict(ADD, files=["calc.py", name], budget=1)])
    journal = os.path.join(p["path"], *name.split("/"))
    os.makedirs(os.path.dirname(journal), exist_ok=True)
    with open(journal, "wb") as f:
        f.write(b"old\n")
    gitops.commit_all(p["path"], "seed journal")
    orchestrator.run(con, "demo", executor=Fake({"calc.py": GOOD_ADD, name: b"old\nmore\n"}), log=lambda *_: None)
    assert states(con)["add"] == "accepted"
    t = db.tasks(con, p["id"])[0]
    assert [a["outcome"] for a in db.attempts(con, t["id"])] == ["accepted"]
    integ = os.path.join(conf.WT_DIR, "demo", "_integration")
    assert gitops.git(["show", "HEAD:" + name], integ) == "old\nmore\n"
    with open(journal, "rb") as f:
        assert f.read() == b"old\n"                                 # the owner's journal is untouched before accept


def test_lock_refuses_a_second_live_runner(env, monkeypatch):
    con, tmp = env
    path = orchestrator.lock("demo")
    monkeypatch.setattr(os, "getpid", lambda: 999999)          # pretend to be another process
    with pytest.raises(orchestrator.Locked):
        orchestrator.lock("demo")
    monkeypatch.undo()
    orchestrator.unlock(path)


def test_plan_is_validated(env):
    con, tmp = env
    project.create(con, "demo", "x", str(tmp / "demo"))
    row = db.project(con, "demo")
    with pytest.raises(ValueError, match="цикл"):
        project.import_plan(con, row, {"tasks": [{"key": "a", "depends": ["b"]}, {"key": "b", "depends": ["a"]}]})
    with pytest.raises(ValueError, match="вне tests/acceptance"):
        project.import_plan(con, row, {"acceptance_files": {"calc.py": "x"}, "tasks": [{"key": "a"}]})


def test_choose_model_ladder():
    h = lambda m, o="rejected", s="x": {"model": m, "outcome": o, "signature": s}
    ms = ["a", "b", "c"]
    assert orchestrator.choose_model(ms, []) == "a"
    assert orchestrator.choose_model(ms, [h("a", s="1")]) == "a"
    assert orchestrator.choose_model(ms, [h("a", s="1"), h("a", s="2")]) == "b"
    assert orchestrator.choose_model(ms, [h("b", s="1"), h("b", s="1")]) == "c"
    assert orchestrator.choose_model(ms, [h("a", "quota")]) == "b"
    assert orchestrator.choose_model(ms, [h("c", "executor_error")]) == "a"
    # a model's share is per task, not per streak: "a" spent two, so it is skipped later too
    assert orchestrator.choose_model(ms, [h("a", s="1"), h("a", s="2"), h("b", s="3"), h("b", s="4")]) == "c"
    assert orchestrator.choose_model(ms, [h(m, s=str(i)) for i, m in enumerate("aabbcc")]) is None
    assert orchestrator.choose_model(ms, [h("a", s="1")], per_model=1) == "b"
    assert orchestrator.choose_model(["solo"], [h("solo", s="1")], per_model=3) == "solo"


def test_task_contract_overrides_the_frame_and_critical_requires_review(env):
    con, tmp = env
    big = "def add(a, b):\n" + "".join(f"    x{i} = {i}\n" for i in range(30)) + "    return a + b\n"
    make(con, tmp, [dict(ADD, budget=1, limits={"lines": 10})])
    orchestrator.run(con, "demo", executor=Fake({"calc.py": big}), log=lambda *_: None)
    t = db.tasks(con, db.project(con, "demo")["id"])[0]
    assert "слишком большое изменение" in db.attempts(con, t["id"])[0]["feedback"] and "пределе 10" in \
        db.attempts(con, t["id"])[0]["feedback"]


def test_critical_task_waits_when_nobody_can_review(env):
    con, tmp = env
    make(con, tmp, [dict(ADD, critical=True)])

    def down(*a):
        raise OSError("router down")

    orchestrator.run(con, "demo", executor=Fake({"calc.py": GOOD_ADD}), log=lambda *_: None, reviewer=down)
    assert states(con)["add"] == "waiting_quota"                # best effort is not allowed for critical code


def test_gate_patterns():
    assert gates.matches("tests/acceptance/x/test_a.py", ["tests/acceptance/**"])
    assert gates.matches("./AGENTS.md", ["AGENTS.md"])
    assert not gates.matches("src/a.py", ["tests/acceptance/**"])
    assert gates.is_dep_file("sub/requirements-dev.txt") and gates.is_dep_file("package.json")
    assert gates.signature(["тесты не прошли"], "FAILED tests/acceptance/test_add.py::test_add - x") == \
        "тесты не прошли|tests/acceptance/test_add.py::test_add"


def test_import_patch_is_rejected_before_build(env, monkeypatch):
    con, tmp = env
    p = make(con, tmp, [dict(ADD, files=["calc.py", "patcher.py"], budget=1)])
    calls = []
    monkeypatch.setattr(gates, "g1", lambda *a, **k: (calls.append("build") or [], ""))
    payload = "import argparse\nargparse.ArgumentParser.parse_args = lambda self: None\n"
    orchestrator.run(con, "demo", executor=Fake({"calc.py": GOOD_ADD, "patcher.py": payload}), log=lambda *_: None)
    task = db.tasks(con, p["id"])[0]
    attempt = db.attempts(con, task["id"])[0]
    assert attempt["outcome"] == "rejected" and task["state"] == "needs_owner"
    assert "подмена модуля при импорте: patcher.py:2" in attempt["feedback"]
    assert calls == []
    integ = str(Path(conf.WT_DIR) / "demo" / "_integration")
    assert "patcher.py" not in gitops.git(["ls-tree", "-r", "--name-only", "HEAD"], integ).splitlines()
    assert not (Path(p["path"]) / "patcher.py").exists()


def test_import_patch_gate_accepts_legitimate_code(env, monkeypatch):
    con, tmp = env
    p = make(con, tmp, [dict(ADD, files=["calc.py", "patcher.py"], budget=1)])
    calls = []
    monkeypatch.setattr(gates, "g1", lambda *a, **k: (calls.append("build") or [], ""))
    good = "import json\n\n\nvalue = json.dumps\n"
    orchestrator.run(con, "demo", executor=Fake({"calc.py": GOOD_ADD, "patcher.py": good}), log=lambda *_: None)
    task = db.tasks(con, p["id"])[0]
    assert [a["outcome"] for a in db.attempts(con, task["id"])] == ["accepted"]
    assert task["state"] == "accepted" and calls == ["build"]


def test_import_patch_gate_covers_aliases_and_indirect_targets():
    def problems(source):
        ch = {"files": [{"path": "app.py"}], "content": {"app.py": {"head": source}}}
        return gates._import_patch_problems(ch)

    bad = [
        ('from builtins import setattr as sa\nimport json\nsa(json, "dumps", str)\n', 3),
        ('from sys import *\nmodules["fake"] = object()\n', 2),
        ('import json\njson.__dict__["dumps"] = str\n', 2),
        ('import sys\nsys.modules["json"]["dumps"] = str\n', 2),
        ('import json\njson: object\njson.dumps = str\n', 3),
    ]
    for source, line in bad:
        assert "подмена модуля при импорте: app.py:" + str(line) in problems(source)
    assert problems("import json\njson: object\n") == []
    assert problems("import json\nx = (json := 1)\njson.dumps = str\n") == []


def test_cancelled_parent_does_not_make_the_split_task_own_test_pending(env):
    con, tmp = env
    own = "tests/acceptance/test_power.py"
    extra = "tests/acceptance/test_power_mul.py"
    p = make(con, tmp, [
        {"key": "hard", "goal": "степень", "files": ["calc.py"], "accept": [own]},
        {"key": "hard-1", "goal": "умножение", "files": ["calc.py"], "accept": [extra]},
        {"key": "hard-2", "goal": "степень", "files": ["calc.py"], "accept": [own], "depends": ["hard-1"]},
    ], accept={own: "def test_power():\n    assert False\n", extra: "def test_mul():\n    assert False\n"})
    rows = {t["key"]: t for t in db.tasks(con, p["id"])}
    db.set_state(con, rows["hard"]["id"], "cancelled", "разбита на hard-1, hard-2")
    # the last split part runs the parent's test itself; the earlier part still waits for it
    assert orchestrator.pending_tests(con, p, "hard-2") == [extra]
    assert orchestrator.pending_tests(con, p, "hard-1") == [own]


def test_shared_test_is_pending_only_for_the_task_that_does_not_own_it(env):
    con, tmp = env
    shared = "tests/acceptance/test_shared.py"
    windows_path = "tests\\acceptance\\test_shared.py"
    future = "tests/acceptance/test_future.py"
    p = make(con, tmp, [
        {"key": "parent", "goal": "родитель", "files": ["calc.py"], "accept": [windows_path, future]},
        {"key": "child", "goal": "ребёнок", "files": ["calc.py"], "accept": [shared]},
    ], accept={shared: "def test_shared():\n    assert False\n", future: "def test_future():\n    assert False\n"})
    # the child runs its own file (other separators are the same file); the parent's unique file stays pending
    assert orchestrator.pending_tests(con, p, "child") == [future]
    assert orchestrator.pending_tests(con, p, "parent") == []


def _write_accept(tmp_path, rel, text):
    target = tmp_path / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return rel.replace("\\", "/")


def test_acceptance_outcomes_reports_all_outcomes(tmp_path):
    rel = _write_accept(tmp_path, "tests/acceptance/t.py",
                        "import pytest\n"
                        "def test_ok():\n    assert True\n"
                        "def test_bad():\n    assert False, 'expected failure'\n"
                        "@pytest.mark.skip(reason='blocked')\n"
                        "def test_skip():\n    pass\n"
                        "def test_error(jc_missing_fixture):\n    pass\n")
    result = gates.acceptance_outcomes(sys.executable, [rel], str(tmp_path), 60, env=dict(os.environ))
    rows = {t["name"]: t for t in result["tests"]}
    assert {n: rows[n]["outcome"] for n in rows} == {
        "test_ok": "passed", "test_bad": "failed", "test_skip": "skipped", "test_error": "error"}
    assert all(t["file"] == rel for t in rows.values())
    assert "expected failure" in rows["test_bad"]["message"]
    assert result["rc"] == 1 and result["tail"]
    assert result["collection_errors"] == []
    assert not list((tmp_path / ".jc").glob("*.xml"))         # the JUnit report is deleted


@pytest.mark.parametrize("body", [
    "import pytest\n@pytest.mark.skip(reason='blocked')\ndef test_p():\n    pass\n",
    "import pytest\n@pytest.mark.skipif(True, reason='blocked')\ndef test_p():\n    pass\n",
    "import pytest\npytest.importorskip('jc_missing_acceptance_dep')\ndef test_p():\n    pass\n",
    "import pytest\n@pytest.mark.xfail(reason='pending')\ndef test_p():\n    assert False\n",
])
def test_acceptance_outcomes_skips_and_xfail_are_not_passed(tmp_path, body):
    rel = _write_accept(tmp_path, "tests/acceptance/t.py", body)
    result = gates.acceptance_outcomes(sys.executable, [rel], str(tmp_path), 60)
    assert [t["outcome"] for t in result["tests"]] == ["skipped"]      # skip/skipif/importorskip/xfail
    assert result["tests"][0]["file"] == rel                            # importorskip skips the whole module
    assert not list((tmp_path / ".jc").glob("*.xml"))


def test_acceptance_outcomes_collection_error(tmp_path):
    rel = _write_accept(tmp_path, "tests/acceptance/t.py",
                        "import jc_missing_acceptance_dep\ndef test_p():\n    pass\n")
    result = gates.acceptance_outcomes(sys.executable, [rel], str(tmp_path), 60)
    assert result["collection_errors"]
    assert result["collection_errors"][0]["file"] == rel
    assert "ModuleNotFoundError" in result["collection_errors"][0]["message"]
    assert result["tests"] == []
    assert not list((tmp_path / ".jc").glob("*.xml"))


def test_acceptance_outcomes_empty_file_is_not_success(tmp_path):
    rel = _write_accept(tmp_path, "tests/acceptance/t.py", "# no collected tests\n")
    result = gates.acceptance_outcomes(sys.executable, [rel], str(tmp_path), 60)
    assert result["tests"] == [] and result["collection_errors"] == []
    assert result["rc"] != 0
    assert not list((tmp_path / ".jc").glob("*.xml"))


def test_acceptance_outcomes_mixed_passed_and_skipped(tmp_path):
    rel = _write_accept(tmp_path, "tests/acceptance/t.py",
                        "import pytest\n"
                        "def test_a():\n    assert True\n"
                        "@pytest.mark.skip(reason='r')\n"
                        "def test_b():\n    pass\n")
    result = gates.acceptance_outcomes(sys.executable, [rel], str(tmp_path), 60)
    assert {t["name"]: t["outcome"] for t in result["tests"]} == {"test_a": "passed", "test_b": "skipped"}
    assert result["collection_errors"] == []


def test_acceptance_outcomes_two_files_one_empty(tmp_path):
    good = _write_accept(tmp_path, "tests/acceptance/a.py", "def test_good():\n    assert True\n")
    _write_accept(tmp_path, "tests/acceptance/b.py", "# no collected tests\n")
    result = gates.acceptance_outcomes(sys.executable, [good, "tests/acceptance/b.py"], str(tmp_path), 60)
    assert [t["name"] for t in result["tests"]] == ["test_good"]
    assert {t["file"] for t in result["tests"]} == {good}
    assert not list((tmp_path / ".jc").glob("*.xml"))


def test_acceptance_outcomes_paths_with_spaces(tmp_path):
    base = tmp_path / "my project dir"
    rel = "tests/acceptance/test ok name.py"
    (base / "tests/acceptance").mkdir(parents=True)
    (base / rel).write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    result = gates.acceptance_outcomes(sys.executable, [rel], str(base), 60)
    rows = {t["name"]: t for t in result["tests"]}
    assert rows["test_ok"]["outcome"] == "passed"
    assert rows["test_ok"]["file"] == rel
    assert result["rc"] == 0
    assert not list((tmp_path / "my project dir" / ".jc").glob("*.xml"))


def test_acceptance_outcomes_passes_env(tmp_path):
    rel = _write_accept(tmp_path, "tests/acceptance/t.py",
                        "import os\n"
                        "def test_env():\n    assert os.environ.get('JC_ACCEPTANCE_ENV') == 'yes'\n")
    result = gates.acceptance_outcomes(sys.executable, [rel], str(tmp_path), 60,
                                       env=dict(os.environ, JC_ACCEPTANCE_ENV="yes"))
    assert [t["outcome"] for t in result["tests"]] == ["passed"]       # the variable reached the test process
    assert result["rc"] == 0


def test_acceptance_outcomes_class_methods_and_params(tmp_path):
    rel = _write_accept(tmp_path, "tests/acceptance/t.py",
                        "import pytest\n"
                        "class TestCls:\n"
                        "    def test_method(self):\n        assert True\n"
                        "    def test_bad_method(self):\n        assert False\n"
                        "@pytest.mark.parametrize('x', [1, 2])\n"
                        "def test_param(x):\n    assert x > 0\n")
    result = gates.acceptance_outcomes(sys.executable, [rel], str(tmp_path), 60)
    rows = {t["name"]: t["outcome"] for t in result["tests"]}
    assert rows == {"test_method": "passed", "test_bad_method": "failed",
                    "test_param[1]": "passed", "test_param[2]": "passed"}
    assert all(t["file"] == rel for t in result["tests"])               # file is known for class methods too
    assert result["rc"] == 1


def test_acceptance_outcomes_missing_report_is_not_success(tmp_path, monkeypatch):
    rel = _write_accept(tmp_path, "tests/acceptance/t.py", "def test_ok():\n    assert True\n")
    monkeypatch.setattr(gates.procs, "run", lambda *a, **k: (0, ""))    # process "ok", no report written
    result = gates.acceptance_outcomes(sys.executable, [rel], str(tmp_path), 60)
    assert result["tests"] == [] and result["collection_errors"] == []
    assert result["rc"] == 0


def test_acceptance_outcomes_corrupt_report_is_not_success(tmp_path, monkeypatch):
    rel = _write_accept(tmp_path, "tests/acceptance/t.py", "def test_ok():\n    assert True\n")

    def fake_run(argv, cwd=None, timeout=600, env=None, shell=False):
        for a in argv:
            if a.startswith("--junitxml="):
                with open(a.split("=", 1)[1], "w", encoding="utf-8") as f:
                    f.write("<broken><xml")                            # a partial/corrupt report
        return 0, "run"

    monkeypatch.setattr(gates.procs, "run", fake_run)
    result = gates.acceptance_outcomes(sys.executable, [rel], str(tmp_path), 60)
    assert result["tests"] == [] and result["collection_errors"] == []
    assert not list((tmp_path / ".jc").glob("*.xml"))                   # still cleaned up


def test_acceptance_outcomes_cleans_report_after_timeout(tmp_path, monkeypatch):
    rel = _write_accept(tmp_path, "tests/acceptance/t.py", "def test_ok():\n    assert True\n")
    monkeypatch.setattr(gates.procs, "run", lambda *a, **k: (None, "timed out"))   # timeout without sleep
    result = gates.acceptance_outcomes(sys.executable, [rel], str(tmp_path), 60)
    assert result["rc"] is None and result["tests"] == []              # a timeout is not success
    assert not list((tmp_path / ".jc").glob("*.xml"))                   # the report is removed anyway


def test_g2_checks_each_acceptance_file(tmp_path):
    good = _write_accept(tmp_path, "tests/acceptance/a.py", "def test_good():\n    assert True\n")
    empty = _write_accept(tmp_path, "tests/acceptance/b.py", "# no collected tests\n")
    skipped = _write_accept(tmp_path, "tests/acceptance/c.py",
                            "import pytest\n@pytest.mark.skip(reason='blocked')\ndef test_p():\n    pass\n")
    failed = _write_accept(tmp_path, "tests/acceptance/d.py", "def test_p():\n    assert False, 'boom'\n")
    cfg = {"test": f'"{sys.executable}" -m pytest {good} -q -p no:cacheprovider', "timeouts": {"test": 60}}
    problems, tail = gates.g2({"accept": [good, empty, skipped, failed]}, cfg, str(tmp_path))
    joined = "\n".join(problems)
    assert f"приёмочный тест не дал тестов: {empty}" in joined
    assert f"приёмочный тест не выполнен (пропущен): {skipped}::test_p" in joined
    assert f"приёмочный тест не пройден: {failed}::test_p" in joined and "boom" in joined
    assert not any(good in p for p in problems)                        # the good file passes silently
    assert tail


@pytest.mark.parametrize('rc', [0, 1])
def test_g2_bare_pytest_does_not_run_acceptance_outcomes(tmp_path, monkeypatch, rc):
    accept = _write_accept(tmp_path, 'tests/acceptance/a.py', 'def test_ok():\n    assert True\n')
    absent = 'tests/acceptance/missing.py'
    commands = []

    def run(cmd, **kwargs):
        commands.append(cmd)
        return rc, 'project output'

    def outcomes(*args, **kwargs):
        raise AssertionError('отдельный прогон без настроенного Python запрещён')

    monkeypatch.setattr(gates.procs, 'run', run)
    monkeypatch.setattr(gates, 'acceptance_outcomes', outcomes)
    problems, tail = gates.g2({'accept': [accept, absent]}, {'test': 'pytest -q'}, str(tmp_path))
    joined = '\n'.join(problems)
    assert commands == ['pytest -q']
    assert f'нет приёмочного теста {absent}' in joined      # former existence checks stay
    assert ('тесты не прошли' in joined) == bool(rc)
    assert 'project output' in tail


def test_g2_explicit_python_with_spaces_keeps_per_file_checks(tmp_path, monkeypatch):
    good = _write_accept(tmp_path, 'tests/acceptance/a.py', 'def test_ok():\n    assert True\n')
    no_tests = _write_accept(tmp_path, 'tests/acceptance/b.py', '# no tests\n')
    skipped = _write_accept(tmp_path, 'tests/acceptance/c.py', '@pytest.mark.skip\ndef test_p(): pass\n')
    collection = _write_accept(tmp_path, 'tests/acceptance/d.py', 'import jc_missing\n')
    failed = _write_accept(tmp_path, 'tests/acceptance/e.py', 'def test_p(): assert False\n')
    python = r'C:\Program Files\Python\python.exe'
    cfg = {'test': f'"{python}" -m pytest -q -p no:cacheprovider', 'timeouts': {'test': 60}}
    commands, calls = [], []
    results = {
        good: {'tests': [{'name': 'test_ok', 'outcome': 'passed', 'file': good, 'message': ''}],
               'rc': 0, 'tail': '', 'collection_errors': []},
        no_tests: {'tests': [], 'rc': 5, 'tail': '', 'collection_errors': []},
        skipped: {'tests': [{'name': 'test_p', 'outcome': 'skipped', 'file': skipped, 'message': ''}],
                  'rc': 0, 'tail': '', 'collection_errors': []},
        collection: {'tests': [], 'rc': 2, 'tail': '',
                     'collection_errors': [{'file': collection, 'message': 'ModuleNotFoundError: jc_missing'}]},
        failed: {'tests': [{'name': 'test_p', 'outcome': 'failed', 'file': failed, 'message': 'boom'}],
                 'rc': 1, 'tail': '', 'collection_errors': []},
    }

    def run(cmd, **kwargs):
        commands.append(cmd)
        return 0, 'main output'

    def outcomes(py, files, cwd, timeout, env=None):
        calls.append((py, list(files)))
        return results[files[0]]

    monkeypatch.setattr(gates.procs, 'run', run)
    monkeypatch.setattr(gates, 'acceptance_outcomes', outcomes)
    problems, _ = gates.g2({'accept': [good, no_tests, skipped, collection, failed]}, cfg, str(tmp_path))
    joined = '\n'.join(problems)
    assert commands == [cfg['test']]
    assert calls == [(python, [f]) for f in (good, no_tests, skipped, collection, failed)]
    assert f'приёмочный тест не дал тестов: {no_tests}' in joined
    assert f'приёмочный тест не выполнен (пропущен): {skipped}::test_p' in joined
    assert f'ошибка сбора приёмочного теста {collection}: ModuleNotFoundError: jc_missing' in joined
    assert f'приёмочный тест не пройден: {failed}::test_p: boom' in joined
    assert not any(good in p for p in problems)


def test_g2_keeps_non_pytest_behavior(tmp_path):
    _write_accept(tmp_path, "tests/acceptance/a.py", "def test_good():\n    assert True\n")
    cfg = {"test": "echo done", "timeouts": {"test": 60}}
    problems, tail = gates.g2({"accept": []}, cfg, str(tmp_path))
    assert problems == [] and "done" in tail                           # a non-pytest command is unchanged


def test_prework_green_runs_real_pytest_with_the_given_env(tmp_path):
    good = _write_accept(tmp_path, "tests/acceptance/a.py",
                         "import os\n"
                         "def test_ok():\n    assert os.environ.get('JC_PREWORK_PROBE') == 'yes'\n")
    bad = _write_accept(tmp_path, "tests/acceptance/b.py", "def test_bad():\n    assert False\n")
    cfg = {"test": f'"{sys.executable}" -m pytest tests/acceptance -q -p no:cacheprovider',
           "timeouts": {"test": 60}}
    e = dict(os.environ, JC_PREWORK_PROBE="yes")
    assert orchestrator.prework_green(cfg, [good], str(tmp_path), e=e) is True
    assert orchestrator.prework_green(cfg, [good, bad], str(tmp_path), e=e) is False
    assert not list((tmp_path / ".jc").glob("acceptance-*.xml"))       # the JUnit report is cleaned up


def test_prework_green_short_circuits_without_an_explicit_python_or_files(tmp_path, monkeypatch):
    _write_accept(tmp_path, "tests/acceptance/a.py", "def test_ok():\n    assert True\n")
    calls = []
    monkeypatch.setattr(gates, "acceptance_outcomes", lambda *a, **k: calls.append(a) or {})
    cfg = {"test": f'"{sys.executable}" -m pytest tests/acceptance -q', "timeouts": {"test": 60}}
    assert orchestrator.prework_green(dict(cfg, test="pytest -q"), ["tests/acceptance/a.py"],
                                      str(tmp_path)) is False
    assert orchestrator.prework_green(dict(cfg, test="echo done"), ["tests/acceptance/a.py"],
                                      str(tmp_path)) is False
    assert orchestrator.prework_green(cfg, [], str(tmp_path)) is False
    assert calls == []


def test_prework_green_needs_a_complete_all_passed_report(tmp_path, monkeypatch):
    a, b = "tests/acceptance/a.py", "tests/acceptance/b.py"
    cfg = {"test": f'"{sys.executable}" -m pytest', "timeouts": {"test": 60}}

    def ok(rel):
        return {"name": "test_ok", "outcome": "passed", "file": rel, "message": ""}

    def report(**kw):
        base = {"rc": 0, "tail": "", "collection_errors": [], "tests": [ok(a), ok(b)]}
        base.update(kw)
        return base

    current = {}
    monkeypatch.setattr(gates, "acceptance_outcomes", lambda *args, **kwargs: current)
    for case in [
        report(rc=1), report(rc=2), report(rc=5), report(rc=None),                 # red or timed out
        report(collection_errors=[{"file": b, "message": "collection failure"}]),
        report(tests=[]), report(tests=[ok(a)]),                                  # empty or partial report
        report(tests=[ok(a), dict(ok(b), outcome="failed")]),
        report(tests=[ok(a), dict(ok(b), outcome="skipped")]),
        report(tests=[ok(a), dict(ok(b), outcome="error")]),
        report(tests=[ok(a), dict(ok(b), outcome="xfailed")]),
        report(tests=[ok(a), dict(ok(b), outcome="unknown")]),                    # only 'passed' is green
    ]:
        current.clear()
        current.update(case)
        assert orchestrator.prework_green(cfg, [a, b], str(tmp_path)) is False, case
    current.clear()
    current.update(report())
    assert orchestrator.prework_green(cfg, [a, b], str(tmp_path)) is True
    current.clear()                                                              # separators are normalized
    current.update(report(tests=[ok("tests\\acceptance\\a.py"), ok("tests/acceptance/b.py")]))
    assert orchestrator.prework_green(cfg, [a, b], str(tmp_path)) is True


EXACT_GREEN_WHY = "приёмочные тесты проходят ещё до работы: проверять нечего"


def _green_report(files):
    return {"tests": [{"name": "test_ok", "outcome": "passed", "file": f, "message": ""} for f in files],
            "rc": 0, "tail": "", "collection_errors": []}


def _attempt_cfg(p):
    cfg = conf.load_project_config(p["path"], p["name"])
    cfg["test"] = f'"{sys.executable}" -m pytest tests/acceptance -q -p no:cacheprovider'
    cfg["review"] = "off"
    return cfg


class Prep:
    """A stand-in brain preparer: it must never be called for a task stopped before the work."""

    def __init__(self):
        self.calls = []

    def __call__(self, model, e, con):
        self.calls.append(model)
        return {"ok": True, "wake": 0.0, "error": ""}


def _finished_attempt(con, task_id, n, outcome):
    cur = con.execute("insert into attempt(task_id, n, model, branch, worktree, base_commit, started) "
                      "values (?,?,?,?,?,?,?)", (task_id, n, "m1", f"jc/x-{n}", f"wt-{n}", "deadbeef", conf.now()))
    con.execute("update attempt set finished=?, outcome=? where id=?", (conf.now(), outcome, cur.lastrowid))
    return cur.lastrowid


def _state_events(con, task_id):
    return [json.loads(r["data"]) for r in con.execute(
        "select data from event where task_id=? and kind='state' order by id", (task_id,))]


def test_prework_green_stops_the_first_attempt_before_any_work(env, monkeypatch):
    con, tmp = env
    rel = "tests/acceptance/test_green.py"
    task = {"key": "green", "goal": "must change behavior", "files": ["calc.py"], "accept": [rel]}
    p = make(con, tmp, [task], accept={rel: "def test_green():\n    assert True\n"})
    monkeypatch.setattr(gates, "acceptance_outcomes",
                        lambda py, files, cwd, timeout, env=None: _green_report(files))
    fake, prep, seen = Fake({"calc.py": GOOD_ADD}), Prep(), []
    row = db.tasks(con, p["id"])[0]
    stats_before = con.execute("select count(*) from model_stat").fetchone()[0]
    assert orchestrator.attempt(con, p, _attempt_cfg(p), row, executor=fake, preparer=prep,
                                log=seen.append) == "stuck"
    saved = db.task_row(con, row["id"])
    assert (saved["state"], saved["why"]) == ("needs_owner", EXACT_GREEN_WHY)
    assert db.attempts(con, row["id"]) == [] and fake.models == [] and prep.calls == []
    assert con.execute("select count(*) from model_stat").fetchone()[0] == stats_before
    assert any(e["to"] == "needs_owner" and e["why"] == EXACT_GREEN_WHY for e in _state_events(con, row["id"]))
    assert any(EXACT_GREEN_WHY in line for line in seen)
    assert sorted(os.listdir(project.wt_root(p["name"]))) == ["_integration"]


def test_prework_green_runs_on_the_code_after_an_accepted_dependency(env):
    con, tmp = env
    dep_rel, child_rel = "tests/acceptance/test_dep.py", "tests/acceptance/test_child.py"
    dep = {"key": "dep", "goal": "feature", "files": ["feature.py"], "accept": [dep_rel]}
    child = {"key": "child", "goal": "follow", "files": ["child.py"], "accept": [child_rel], "depends": ["dep"]}
    accept = {
        dep_rel: "from feature import VALUE\n\n\ndef test_dep():\n    assert VALUE == 1\n",
        child_rel: "import os\n\n\ndef test_child():\n"
                   "    here = os.path.dirname(os.path.abspath(__file__))\n"
                   "    assert os.path.exists(os.path.join(here, '..', '..', 'feature.py'))\n",
    }
    p = make(con, tmp, [dep, child], accept=accept)
    cfg = _attempt_cfg(p)
    t_dep, t_child = db.tasks(con, p["id"])
    dep_fake = Fake({"feature.py": "VALUE = 1\n"})
    assert orchestrator.attempt(con, p, cfg, t_dep, executor=dep_fake, log=lambda *_: None) == "accepted"
    assert dep_fake.models == ["m1"]
    # the dependency is in the integration now: the child's test passes before its own work starts
    fake, prep = Fake({"child.py": "x = 1\n"}), Prep()
    assert orchestrator.attempt(con, p, cfg, db.task_row(con, t_child["id"]), executor=fake, preparer=prep,
                                log=lambda *_: None) == "stuck"
    assert fake.models == [] and prep.calls == [] and db.attempts(con, t_child["id"]) == []
    assert db.task_row(con, t_child["id"])["why"] == EXACT_GREEN_WHY


def test_allow_green_task_is_not_stopped_by_a_green_test(env, monkeypatch):
    con, tmp = env
    rel = "tests/acceptance/test_green.py"
    task = {"key": "green", "goal": "refactor", "files": ["calc.py"], "accept": [rel], "allow_green": True}
    p = make(con, tmp, [task], accept={rel: "def test_green():\n    assert True\n"})
    fake, marks = Fake({"calc.py": GOOD_ADD}), []
    monkeypatch.setattr(gates, "acceptance_outcomes",
                        lambda py, files, cwd, timeout, env=None: marks.append(bool(fake.models)) or _green_report(files))
    row = db.tasks(con, p["id"])[0]
    assert orchestrator.attempt(con, p, _attempt_cfg(p), row, executor=fake, log=lambda *_: None) == "accepted"
    assert fake.models == ["m1"]
    assert marks and all(marks)                          # only g2's own check, after the executor ran


def test_red_acceptance_test_keeps_the_normal_path(env, monkeypatch):
    con, tmp = env
    rel = "tests/acceptance/test_red.py"
    task = {"key": "red", "goal": "g", "files": ["calc.py"], "accept": [rel]}
    p = make(con, tmp, [task], accept={rel: "def test_red():\n    assert False\n"})
    fake, marks = Fake({"calc.py": GOOD_ADD}), []

    def outcomes(py, files, cwd, timeout, env=None):
        marks.append(bool(fake.models))
        if not fake.models:                              # the preflight sees the real red test
            return {"tests": [{"name": "test_red", "outcome": "failed", "file": files[0], "message": "boom"}],
                    "rc": 1, "tail": "", "collection_errors": []}
        return _green_report(files)

    monkeypatch.setattr(gates, "acceptance_outcomes", outcomes)
    monkeypatch.setattr(gates.procs, "run", lambda *a, **k: (0, "ok"))     # only the structured report is judged
    row = db.tasks(con, p["id"])[0]
    assert orchestrator.attempt(con, p, _attempt_cfg(p), row, executor=fake, log=lambda *_: None) == "accepted"
    assert fake.models == ["m1"] and marks[0] is False   # the preflight ran, then the executor got the task
    assert db.task_row(con, row["id"])["state"] == "accepted"


@pytest.mark.parametrize("outcomes", [("quota",), ("interrupted",), ("quota", "interrupted")])
def test_preflight_again_after_not_budget_attempts(env, monkeypatch, outcomes):
    con, tmp = env
    rel = "tests/acceptance/test_green.py"
    task = {"key": "green", "goal": "g", "files": ["calc.py"], "accept": [rel]}
    p = make(con, tmp, [task], accept={rel: "def test_green():\n    assert True\n"})
    row = db.tasks(con, p["id"])[0]
    for i, outcome in enumerate(outcomes, 1):
        _finished_attempt(con, row["id"], i, outcome)
    monkeypatch.setattr(gates, "acceptance_outcomes",
                        lambda py, files, cwd, timeout, env=None: _green_report(files))
    fake, prep = Fake({"calc.py": GOOD_ADD}), Prep()
    assert orchestrator.attempt(con, p, _attempt_cfg(p), row, executor=fake, preparer=prep,
                                log=lambda *_: None) == "stuck"
    assert fake.models == [] and prep.calls == []
    assert len(db.attempts(con, row["id"])) == len(outcomes)      # no new attempt was written
    assert db.task_row(con, row["id"])["why"] == EXACT_GREEN_WHY


def test_no_preflight_after_a_counted_rejected_attempt(env, monkeypatch):
    con, tmp = env
    rel = "tests/acceptance/test_green.py"
    task = {"key": "green", "goal": "g", "files": ["calc.py"], "accept": [rel]}
    p = make(con, tmp, [task], accept={rel: "def test_green():\n    assert True\n"})
    row = db.tasks(con, p["id"])[0]
    rejected = _finished_attempt(con, row["id"], 1, "rejected")
    fake, marks = Fake({"calc.py": GOOD_ADD}), []
    monkeypatch.setattr(gates, "acceptance_outcomes",
                        lambda py, files, cwd, timeout, env=None: marks.append(bool(fake.models)) or _green_report(files))
    assert orchestrator.attempt(con, p, _attempt_cfg(p), row, executor=fake, log=lambda *_: None) == "accepted"
    assert fake.models == ["m1"]
    assert marks and all(marks)                          # no preflight before the executor: the failure counts
    assert [a["outcome"] for a in db.attempts(con, row["id"])] == ["rejected", "accepted"]
    assert rejected in [a["id"] for a in db.attempts(con, row["id"])]


@pytest.mark.parametrize("kind, report", [
    ("skipped", {"tests": [{"name": "test_p", "outcome": "skipped", "file": "tests/acceptance/test_case.py",
                            "message": ""}], "rc": 0, "tail": "", "collection_errors": []}),
    ("collection", {"tests": [], "rc": 2, "tail": "",
                    "collection_errors": [{"file": "tests/acceptance/test_case.py", "message": "ImportError"}]}),
    ("empty", {"tests": [], "rc": 5, "tail": "", "collection_errors": []}),
    ("timeout", {"tests": [{"name": "test_p", "outcome": "passed", "file": "tests/acceptance/test_case.py",
                            "message": ""}], "rc": None, "tail": "", "collection_errors": []}),
])
def test_not_fully_green_reports_do_not_stop_the_attempt(env, monkeypatch, kind, report):
    con, tmp = env
    rel = "tests/acceptance/test_case.py"
    task = {"key": "case", "goal": "g", "files": ["calc.py"], "accept": [rel]}
    p = make(con, tmp, [task], accept={rel: "def test_case():\n    assert True\n"})
    monkeypatch.setattr(gates, "acceptance_outcomes", lambda *a, **k: report)
    monkeypatch.setattr(gates.procs, "run", lambda *a, **k: (0, "ok"))
    fake = Fake({"calc.py": GOOD_ADD})
    row = db.tasks(con, p["id"])[0]
    orchestrator.attempt(con, p, _attempt_cfg(p), row, executor=fake, log=lambda *_: None)
    assert fake.models == ["m1"], kind                   # the normal path went on to the executor
    assert db.task_row(con, row["id"])["why"] != EXACT_GREEN_WHY, kind


def test_normalize_eol_gives_each_file_its_own_endings(tmp_path):
    repo = str(tmp_path / "r")
    os.makedirs(repo)
    gitops.git(["init", "-q", "-b", "main"], repo)
    files = {"lf.py": b"a\nb\n", "crlf.ps1": b"a\r\nb\r\n", "data.bin": b"\0\r\n", "kept.py": b"k\n"}
    for name, data in files.items():
        Path(repo, name).write_bytes(data)
    gitops.git(["add", "-A"], repo)
    gitops.git(["commit", "-q", "-m", "base"], repo)
    base = gitops.head(repo)
    Path(repo, "kept.py").write_bytes(b"k\r\nnew\r\n")             # the executor's own commit, CRLF inside
    gitops.git(["add", "-A"], repo)
    gitops.git(["commit", "-q", "-m", "executor"], repo)
    Path(repo, "lf.py").write_bytes(b"a\r\nb\r\nc\r\n")            # a whole LF file written back with CRLF
    Path(repo, "crlf.ps1").write_bytes(b"a\r\nb\r\nc\r\n")         # it had CRLF: its own endings
    Path(repo, "data.bin").write_bytes(b"\0\r\n\r\n")              # binary: never touched
    Path(repo, "new.py").write_bytes(b"x = 1\r\n")                 # a new file: LF, as the repository keeps
    Path(repo, "run.cmd").write_bytes(b"@echo off\r\n")            # a new .cmd keeps CRLF
    assert sorted(gitops.normalize_eol(repo, base)) == ["kept.py", "lf.py", "new.py"]
    assert Path(repo, "lf.py").read_bytes() == b"a\nb\nc\n"
    assert Path(repo, "kept.py").read_bytes() == b"k\nnew\n"
    assert Path(repo, "new.py").read_bytes() == b"x = 1\n"
    assert Path(repo, "crlf.ps1").read_bytes() == b"a\r\nb\r\nc\r\n"
    assert Path(repo, "data.bin").read_bytes() == b"\0\r\n\r\n"
    assert Path(repo, "run.cmd").read_bytes() == b"@echo off\r\n"


def test_crlf_rewrite_of_a_whole_file_is_not_a_big_change(env):
    """30.11.2026: swarm/smart wrote planner.py back with CRLF over LF; a 195-line change came to 1653 lines and
    the size limit rejected it, again and again. The program restores the endings, the change is judged as it is."""
    con, tmp = env
    p = make(con, tmp, [ADD, MUL])
    padded = "".join(f"# строка {i}\n" for i in range(300)) + GOOD_ADD
    with_mul = padded + "\n\ndef mul(a, b):\n    return a * b\n"
    fake = Fake({"calc.py": padded.encode()}, {"calc.py": with_mul.replace("\n", "\r\n").encode()})
    s = orchestrator.run(con, "demo", executor=fake, log=lambda *_: None)
    assert s["all_accepted"], states(con)
    integ = os.path.join(conf.WT_DIR, "demo", "_integration")
    assert b"\r\n" not in Path(integ, "calc.py").read_bytes()
    rows = con.execute("select data from event where kind='eol'").fetchall()
    assert rows and "calc.py" in rows[-1]["data"]


def test_lang_of_mixed_lists_and_purity():
    assert project.lang_of([]) == ""
    assert project.lang_of(["README"]) == ""
    assert project.lang_of(["src/*"]) == ""
    assert project.lang_of(["a.py", "b.ts", "c.tsx"]) == "typescript"
    assert project.lang_of(["a.ts", "b.py"]) == "typescript"
    assert project.lang_of(["a.py", "b.ts"]) == "python"
    assert project.lang_of(["a.ps1", "b.py", "c.psm1"]) == "powershell"
    assert project.lang_of(["a.yml", "b.py", "c.toml"]) == "config"
    assert project.lang_of(["a.md", "b.txt", "c.py"]) == "text"
    assert project.lang_of(["a.rs", "b.go"]) == "rs"
    assert project.lang_of(["src/file.PY"]) == "python"
    assert project.lang_of(["src/**/*." + "py".upper()]) == "python"
    assert project.lang_of(["x.unknown"]) == "unknown"
    files = ["a.py", "b.ts"]
    before = list(files)
    assert project.lang_of(files) == "python"
    assert files == before


def test_task_kind_lang_migration(tmp_path):
    path = str(tmp_path / "old.db")
    old = sqlite3.connect(path)
    old.executescript(db.SCHEMA)
    old.execute("insert into project(id,name,path,created) values (1,'p',?,'stamp')", (str(tmp_path),))
    old.execute("insert into task(project_id,key,title,goal,files,state,created,updated) values (1,'old','old','old','[\"old.py\"]','ready','stamp','stamp')")
    old.commit()
    old.close()
    con = db.connect(path)
    try:
        columns = {r["name"] for r in con.execute("pragma table_info(task)")}
        assert {"kind", "lang"} <= columns
        legacy = db.tasks(con, 1)[0]
        assert legacy["kind"] == "feature"
        assert legacy["lang"] == ""
    finally:
        con.close()


def test_task_metadata_saved(env):
    con, tmp = env
    p = project.create(con, "demo", "x", str(tmp / "demo"))
    row = db.project(con, "demo")
    tid = project.add_task(con, row, "k", "title", "goal", files=["a.ts", "b.py"], kind="fix")
    r = db.task_row(con, tid)
    assert r["kind"] == "fix"
    assert r["lang"] == "typescript"


def test_import_plan_passes_kind(env):
    con, tmp = env
    p = project.create(con, "demo", "x", str(tmp / "demo"))
    row = db.project(con, "demo")
    ids = project.import_plan(con, row, {"tasks": [{"key": "a", "goal": "g", "files": ["guide.md"], "kind": "docs"},
                                                  {"key": "b", "goal": "g", "files": []}]})
    assert (db.task_row(con, ids[0])["kind"], db.task_row(con, ids[0])["lang"]) == ("docs", "text")
    assert (db.task_row(con, ids[1])["kind"], db.task_row(con, ids[1])["lang"]) == ("feature", "")


def test_run_keeps_the_users_callback_and_stamps_finish(env):
    con, tmp = env
    make(con, tmp, [dict(ADD, budget=1)])
    seen = []
    summary = orchestrator.run(con, "demo", executor=Fake({"calc.py": GOOD_ADD}), log=seen.append)
    assert summary["all_accepted"] and seen
    assert any("add: принято" in line for line in seen)
    assert all(re.match(r"^\[\d{2}:\d{2}:\d{2}\] ", line) for line in seen)
    assert all(len(re.findall(r"\[\d{2}:\d{2}:\d{2}\] ", line)) == 1 for line in seen)


def test_run_stamps_the_error_line_before_handing_over(env):
    con, tmp = env
    make(con, tmp, [dict(ADD, budget=1)])
    seen = []
    orchestrator.run(con, "demo", executor=Fake({"error": "мозг не ответил"}), log=seen.append)
    assert states(con)["add"] == "needs_owner"
    lines = [line for line in seen if "add:" in line]
    assert any("не отработал" in line and "мозг не ответил" in line for line in lines)
    assert all(re.match(r"^\[\d{2}:\d{2}:\d{2}\] ", line) for line in seen)


def _cli_with_log(argv):
    stdout, stderr = sys.stdout, sys.stderr
    stream = None
    try:
        rc = cli.main(argv)
        stream = sys.stdout
    finally:
        if sys.stdout is not stdout:
            stream = sys.stdout
        sys.stdout, sys.stderr = stdout, stderr
        if stream is not None and stream is not stdout:
            stream.close()
    return rc


@pytest.mark.parametrize("plan, word", [({"calc.py": GOOD_ADD}, "принято"), ({"error": "сбой исполнителя"}, "не отработал")])
def test_cli_log_shows_finish_and_error_with_time(env, monkeypatch, tmp_path, plan, word):
    con, tmp = env
    make(con, tmp, [dict(ADD, budget=1)])
    logfile = tmp_path / "run.log"
    real_run = orchestrator.run

    def run(*args, **kwargs):
        return real_run(*args, executor=Fake(plan), **kwargs)

    monkeypatch.setattr(orchestrator, "run", run)
    assert _cli_with_log(["run", "demo", "--log", str(logfile)]) == 0
    lines = logfile.read_text(encoding="utf-8").splitlines()
    events = [line for line in lines if "add:" in line or "итог:" in line]
    assert events and any(word in line for line in events)
    assert any("итог:" in line for line in events)             # the run's final line is stamped too
    assert all(re.match(r"^\[\d{2}:\d{2}:\d{2}\] ", line) for line in events)
    assert all(len(re.findall(r"\[\d{2}:\d{2}:\d{2}\] ", line)) == 1 for line in events)


def test_stamped_log_marks_each_line_once_and_keeps_the_callback():
    seen = []
    sentinel = object()

    def callback(text):
        seen.append(text)
        return sentinel

    write = orchestrator.stamped_log(orchestrator.stamped_log(callback))
    write("первая\n[12:34:56] уже с меткой\nтретья\r\n")
    assert len(seen) == 1                                      # nested wrappers share one callback call
    lines = seen[0].splitlines()
    assert len(lines) == 3 and lines[1].startswith("[12:34:56] уже с меткой")
    assert all(len(re.findall(r"\[\d{2}:\d{2}:\d{2}\] ", line)) == 1 for line in lines)
    marker = object()
    assert write(marker) is sentinel                           # the callback's return value survives
    assert seen[1] is marker                                   # non-str messages reach it unchanged


def test_run_passes_one_stamped_callback_to_recover_and_split(env, monkeypatch):
    con, tmp = env
    make(con, tmp, [dict(ADD, budget=1)])
    seen = []

    def recover(c, p, e=None, log=print):
        log("восстановление: тест\nвторая строка")
        return []

    def split(c, p, task, cfg, asker=None, red_check=None, log=print):
        log(f"{task['key']}: разбита на add-1, add-2 (m1)")
        return []

    monkeypatch.setattr(orchestrator, "recover", recover)
    monkeypatch.setattr(planner, "split", split)
    orchestrator.run(con, "demo", executor=Fake({"calc.py": BAD_ADD}), log=seen.append)
    lines = [line for line in "\n".join(seen).splitlines() if "восстановление" in line or "разбита" in line
             or "вторая строка" in line]
    assert len(lines) == 3
    assert all(len(re.findall(r"\[\d{2}:\d{2}:\d{2}\] ", line)) == 1 for line in lines)


def test_do_log_appends_to_existing_file_with_live_lines(env, monkeypatch, tmp_path):
    con, tmp = env
    make(con, tmp, [dict(ADD, budget=1)])
    logfile = tmp_path / "do.log"
    logfile.write_text("старая строка\n", encoding="utf-8")
    snapshots = []
    seen_log = []
    real_run = orchestrator.run
    real_log = cli._log

    def executor(*args, **kwargs):
        snapshots.append(sys.stdout.line_buffering)
        return Fake({"calc.py": GOOD_ADD})(*args, **kwargs)

    def spy_log(text):
        seen_log.append(text)
        return real_log(text)

    monkeypatch.setattr(cli, "_log", spy_log)
    monkeypatch.setattr(orchestrator, "run", lambda *a, **k: real_run(*a, executor=executor, **k))
    monkeypatch.setattr(gates, "g1", lambda *a, **k: ([], ""))
    monkeypatch.setattr(gates, "g2", lambda *a, **k: ([], "ok"))
    monkeypatch.setattr(planner, "make", lambda *a, **k: {"id": "draft"})
    monkeypatch.setattr(planner, "summary_md", lambda *a: "draft ready")
    monkeypatch.setattr(planner, "approve", lambda *a, **k: {})
    assert _cli_with_log(["do", "demo", "сложение", "--yes", "--log", str(logfile)]) == 0
    text = logfile.read_text(encoding="utf-8")
    assert text.startswith("старая строка\n") and snapshots and snapshots[0]
    assert any("add:" in line for line in seen_log)            # do really passed its callback into run
    events = [line for line in text.splitlines()[1:] if "add:" in line or "итог:" in line]
    assert events and all(len(re.findall(r"\[\d{2}:\d{2}:\d{2}\] ", line)) == 1 for line in events)


def test_conf_modes_normal_and_independence(tmp_path, monkeypatch):
    monkeypatch.setattr(conf, "find_pytest_python", lambda: "python")
    monkeypatch.setattr(conf, "PROFILE", str(tmp_path / "profile"))
    base = conf.default_project_config()
    assert base["mode"] == conf.DEFAULT_MODE == "normal"
    assert set(conf.MODES) == {"fast", "normal", "deep"}
    before = copy.deepcopy(base)
    modes_before = copy.deepcopy(conf.MODES)
    normal = conf.apply_mode(base, "normal")
    assert normal == base
    assert normal is not base
    normal["timeouts"]["nested"] = 1
    normal["protected"].append("sentinel")
    normal["models"].append("custom/model")
    assert base == before
    assert conf.MODES == modes_before
    for value in (None, "", "typo"):
        assert conf.normalize_mode(value) == "normal"
        assert conf.apply_mode(base, value) == base


def test_conf_load_project_config_normalizes_mode(tmp_path, monkeypatch):
    monkeypatch.setattr(conf, "find_pytest_python", lambda: "python")
    monkeypatch.setattr(conf, "PROFILE", str(tmp_path / "profile"))
    base = conf.default_project_config()
    before = copy.deepcopy(base)
    config_path = tmp_path / conf.PROJECT_FILE
    for raw, expected in (("deep", "deep"), ("", "normal"), ("typo", "normal"), (None, "normal")):
        config_path.write_text(__import__("json").dumps({"mode": raw}), encoding="utf-8")
        loaded = conf.load_project_config(str(tmp_path))
        assert loaded["mode"] == expected
    config_path.write_text(__import__("json").dumps({"mode": "deep", "timeouts": {"test": 71}}), encoding="utf-8")
    loaded = conf.load_project_config(str(tmp_path))
    assert loaded["mode"] == "deep"
    assert loaded["timeouts"]["test"] == 71
    assert loaded["timeouts"]["executor"] == before["timeouts"]["executor"]


def test_task_kind_invalid_argparse_returns_2_and_does_not_add_task(env):
    import contextlib, io
    con, tmp = env
    p = project.create(con, "demo", "x", str(tmp / "demo"))
    before = con.execute("select count(*) from task where project_id=?", (p["id"],)).fetchone()[0]
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = cli.main(["task", "demo", "bad-kind", "--title", "t", "--goal", "g", "--kind", "nope"])
    assert rc == 2
    assert "error" in err.getvalue().lower() or "invalid choice" in err.getvalue().lower()
    after = con.execute("select count(*) from task where project_id=?", (p["id"],)).fetchone()[0]
    assert before == after
