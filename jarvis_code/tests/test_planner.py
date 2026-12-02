"""Planner without real models: a fake asker answers; git, pytest and the program's checks are real."""
import json
import os
import sys
from copy import deepcopy

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from jarvis_code import conf, context, db, gitops, orchestrator, packet, planner, project, review  # noqa: E402

ACCEPT_VERDICT = "ВЕРДИКТ: принять\nИСПРАВИТЬ:\nнет\nРИСКИ:\n- мало крайних случаев\n"
ADD = "def add(a, b):\n    return a + b\n"
MUL_TEST = "from calc import mul\n\n\ndef test_mul():\n    assert mul(2, 3) == 6\n    assert mul(-1, 5) == -5\n"
ADD_TEST = "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n"


@pytest.fixture
def env(tmp_path, monkeypatch):
    prof = tmp_path / "profile"
    for k, v in (("PROFILE", prof), ("DB_PATH", prof / "jc.db"), ("WT_DIR", prof / "wt"), ("LOCK_DIR", prof / "locks")):
        monkeypatch.setattr(conf, k, str(v))
    monkeypatch.setattr(conf, "DEFAULT_MODELS", ["m1", "m2"])
    monkeypatch.setattr(conf, "DEFAULT_REVIEWERS", ["r1/x"])
    monkeypatch.setattr(review, "ask", lambda *a, **k: "ВЕРДИКТ: принять\nИСПРАВИТЬ:\nнет\nРИСКИ:\nнет")

    def no_planner(*a, **k):
        raise RuntimeError("нет планировщика в тестах")

    monkeypatch.setattr(planner, "ask", no_planner)
    con = db.connect(str(prof / "jc.db"))
    p = project.create(con, "calc", "калькулятор", str(tmp_path / "calc"))
    with open(os.path.join(p["path"], "calc.py"), "w", encoding="utf-8") as f:
        f.write(ADD)
    gitops.git(["add", "-A"], p["path"])
    gitops.git(["commit", "-q", "-m", "add"], p["path"])
    yield con, db.project(con, "calc")
    con.close()


def plan_text(tasks, files, summary="умножение"):
    return "Вот план:\n```json\n" + json.dumps({"summary": summary, "questions": [], "assumptions": [],
                                                 "acceptance_files": files, "tasks": tasks}, ensure_ascii=False) + "\n```"


MUL_TASK = {"key": "mul", "title": "умножение", "goal": "в calc.py функция mul(a, b) — произведение",
            "files": ["calc.py"], "accept": ["tests/acceptance/test_mul.py"]}


class Asker:
    """Answers by role: planner answers come from `plans` in order, critic answers from `critics`."""

    def __init__(self, plans, critics=(ACCEPT_VERDICT,), fail=()):
        self.plans, self.critics, self.fail = list(plans), list(critics), set(fail)
        self.calls = []

    def __call__(self, model, prompt, wt, timeout, e, system):
        self.calls.append((model, system, prompt))
        if model in self.fail:
            raise RuntimeError(f"{model} недоступен")
        if system == review.SYSTEM:
            return self.critics.pop(0) if len(self.critics) > 1 else self.critics[0]
        return self.plans.pop(0) if len(self.plans) > 1 else self.plans[0]


def cfg_of(p, **over):
    cfg = conf.load_project_config(p["path"], p["name"])
    cfg.update(planners=["pl/a", "pl/b"], critics=["cr/x"], **over)
    return cfg


class ByKey:
    """A fake executor that writes files depending on the task key in the worktree name (<key>-<n>)."""

    def __init__(self, mapping):
        self.mapping, self.keys = mapping, []

    def __call__(self, wt, message, model, title, timeout, on_session=None, e=None):
        key = os.path.basename(wt).rsplit("-", 1)[0]
        self.keys.append(key)
        for rel, text in (self.mapping.get(key) or {}).items():
            full = os.path.join(wt, *rel.split("/"))
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "w", encoding="utf-8") as f:
                f.write(text)
        return {"session": "s", "text": "ok", "tools": [], "tokens": 1, "rc": 0, "error": "", "timed_out": False,
                "finished": True, "secs": 0.1, "model": model, "quota": False}


def test_context_is_compact_and_points_at_the_related_code(env):
    con, p = env
    integ = gitops.ensure_integration(p["path"], p["base"], p["integration"], project.wt_root("calc"))
    gitops.sync_with_base(integ, p["base"])
    ctx = context.build(con, p, "добавь умножение mul рядом с add в calc", conf.load_project_config(p["path"]), integ,
                        budget=20000)
    assert "Карта кода" in ctx and "def add" in ctx and "## Файл calc.py" in ctx and len(ctx) <= 20000
    assert "Защищённые файлы" in ctx and "tests/acceptance/**" in ctx


def test_valid_plan_becomes_a_draft_then_runs_after_approval(env):
    con, p = env
    asker = Asker([plan_text([MUL_TASK], {"tests/acceptance/test_mul.py": MUL_TEST})])
    draft = planner.make(con, p, "добавь умножение", cfg_of(p), asker=asker, log=lambda *_: None)
    assert draft["planner"] == "pl/a" and draft["critic"]["verdict"] == "accept" and draft["status"] == "draft"
    assert "mul" in planner.summary_md(draft) and "мало крайних случаев" in planner.summary_md(draft)
    assert not db.tasks(con, p["id"])                                   # nothing runs before approval
    planner.approve(con, p)
    orchestrator.run(con, "calc", executor=ByKey({"mul": {"calc.py": ADD + "\n\ndef mul(a, b):\n    return a * b\n"}}),
                     log=lambda *_: None)
    assert {t["key"]: t["state"] for t in db.tasks(con, p["id"])} == {"mul": "accepted"}


def test_plan_problems_go_back_to_the_model_with_the_list(env):
    con, p = env
    green = dict(MUL_TASK, key="dup", accept=["tests/acceptance/test_add.py"], files=["calc.py", "nope.py"])
    bad = plan_text([green], {"tests/acceptance/test_add.py": ADD_TEST})
    good = plan_text([MUL_TASK], {"tests/acceptance/test_mul.py": MUL_TEST})
    asker = Asker([bad, good])
    draft = planner.make(con, p, "умножение", cfg_of(p), asker=asker, log=lambda *_: None)
    assert draft["plan"]["tasks"][0]["key"] == "mul"
    second = [c for c in asker.calls if c[1] == planner.SYSTEM][1][2]
    assert "файла nope.py нет в проекте" in second
    # the green test is caught only once the frame is fine: send a plan whose only fault is an already passing test
    asker2 = Asker([plan_text([dict(MUL_TASK, key="dup2", accept=["tests/acceptance/test_add2.py"])],
                              {"tests/acceptance/test_add2.py": ADD_TEST}), good])
    planner.make(con, p, "умножение", cfg_of(p), asker=asker2, log=lambda *_: None)
    assert "уже проходит на текущем коде" in [c for c in asker2.calls if c[1] == planner.SYSTEM][1][2]


def test_next_planner_takes_over_and_none_means_plan_error(env):
    con, p = env
    good = plan_text([MUL_TASK], {"tests/acceptance/test_mul.py": MUL_TEST})
    draft = planner.make(con, p, "умножение", cfg_of(p), asker=Asker([good], fail={"pl/a"}), log=lambda *_: None)
    assert draft["planner"] == "pl/b"
    with pytest.raises(planner.PlanError):
        planner.make(con, p, "умножение", cfg_of(p), asker=Asker([good], fail={"pl/a", "pl/b"}), log=lambda *_: None)
    with pytest.raises(planner.PlanError):                              # answers, but never a valid plan
        planner.make(con, p, "умножение", cfg_of(p), asker=Asker(["нет плана"]), log=lambda *_: None)


def test_plan_without_any_critic_is_still_a_draft_and_says_so(env):
    con, p = env
    good = plan_text([MUL_TASK], {"tests/acceptance/test_mul.py": MUL_TEST})
    lines = []
    draft = planner.make(con, p, "умножение", cfg_of(p), asker=Asker([good], fail={"cr/x"}), log=lines.append)
    assert draft["critic"] is None and "Критик не ответил" in planner.summary_md(draft)
    assert any("критик cr/x не ответил" in s for s in lines) and any(s.startswith("планировщик pl/a") for s in lines)


def test_planning_stops_at_its_total_time_limit(env):
    con, p = env
    with pytest.raises(planner.PlanError, match="предел"):
        planner.make(con, p, "умножение", cfg_of(p, timeouts={"plan_total": 30}),
                     asker=Asker(["```json\n{}\n```"]), log=lambda *_: None)


def test_critic_fix_gets_one_revision_that_must_pass_the_checks(env):
    con, p = env
    first = plan_text([MUL_TASK], {"tests/acceptance/test_mul.py": MUL_TEST})
    zero_test = MUL_TEST.replace("assert mul(-1, 5) == -5", "assert mul(-1, 5) == -5\n    assert mul(0, 7) == 0")
    revised = plan_text([MUL_TASK], {"tests/acceptance/test_mul.py": zero_test})
    critic = "ВЕРДИКТ: исправить\nИСПРАВИТЬ:\n1) mul — нет случая с нулём — добавить mul(0, 7)\nРИСКИ:\nнет"
    draft = planner.make(con, p, "умножение", cfg_of(p), asker=Asker([first, revised], [critic]), log=lambda *_: None)
    assert "mul(0, 7)" in draft["plan"]["acceptance_files"]["tests/acceptance/test_mul.py"]
    assert draft["critic"]["verdict"] == "fix" and any("после критика" in h for h in draft["history"])


def test_critic_call_is_limited_by_the_remaining_planning_time(env, monkeypatch):
    con, p = env
    monkeypatch.setattr(planner.time, "monotonic", lambda: 0.0)
    cfg = cfg_of(p, timeouts={"plan": 900, "plan_total": 100})
    answer = plan_text([MUL_TASK], {MUL_TASK["accept"][0]: MUL_TEST})
    calls = []

    def asker(model, prompt, wt, timeout, e, system):
        if system == planner.SYSTEM:
            return answer
        calls.append((model, timeout))
        return ACCEPT_VERDICT

    planner.make(con, p, "умножение", cfg, asker=asker, red_check=lambda *a: [], log=lambda *_: None)
    assert calls == [("cr/x", 100)]          # the critic may not outlive the overall planning limit


def test_blank_critic_answer_moves_to_the_next_candidate_once(env):
    con, p = env
    cfg = cfg_of(p)
    cfg["critics"] = ["cr/x", "cr/y"]
    answer = plan_text([MUL_TASK], {MUL_TASK["accept"][0]: MUL_TEST})
    calls = []

    def asker(model, prompt, wt, timeout, e, system):
        if system == planner.SYSTEM:
            return answer
        calls.append(model)
        return "   \n" if model == "cr/x" else ACCEPT_VERDICT

    draft = planner.make(con, p, "умножение", cfg, asker=asker, red_check=lambda *a: [], log=lambda *_: None)
    assert calls == ["cr/x", "cr/y"]         # one pass over the blank answer, not a second round for it
    assert draft["critic"]["model"] == "cr/y"


def test_stuck_task_is_split_once_and_its_dependents_follow_the_last_part(env):
    con, p = env
    project.import_plan(con, p, {
        "acceptance_files": {"tests/acceptance/test_hard.py": "from calc import power\n\n\ndef test_power():\n"
                                                              "    assert power(2, 10) == 1024\n",
                             "tests/acceptance/test_dep.py": "from calc import square\n\n\ndef test_square():\n"
                                                             "    assert square(3) == 9\n"},
        "tasks": [{"key": "hard", "title": "степень", "goal": "power(a, n)", "files": ["calc.py"],
                   "accept": ["tests/acceptance/test_hard.py"], "budget": 2},
                  {"key": "dep", "title": "квадрат", "goal": "square(x) через power", "files": ["calc.py"],
                   "accept": ["tests/acceptance/test_dep.py"], "depends": ["hard"]}]})
    split_plan = plan_text(
        [{"key": "hard-1", "title": "умножение", "goal": "mul(a, b)", "files": ["calc.py"],
          "accept": ["tests/acceptance/test_hard_mul.py"]},
         {"key": "hard-2", "title": "степень через mul", "goal": "power(a, n)", "files": ["calc.py"],
          "accept": ["tests/acceptance/test_hard.py"], "depends": ["hard-1"]}],
        {"tests/acceptance/test_hard_mul.py": MUL_TEST})
    with_mul = ADD + "\n\ndef mul(a, b):\n    return a * b\n"
    with_pow = with_mul + "\n\ndef power(a, n):\n    r = 1\n    for _ in range(n):\n        r = mul(r, a)\n    return r\n"
    executor = ByKey({"hard": {"calc.py": ADD + "\n\ndef power(a, n):\n    return 0\n"},      # always wrong
                      "hard-1": {"calc.py": with_mul}, "hard-2": {"calc.py": with_pow},
                      "dep": {"calc.py": with_pow + "\n\ndef square(x):\n    return power(x, 2)\n"}})
    orchestrator.run(con, "calc", executor=executor, log=lambda *_: None, planner_asker=Asker([split_plan]))
    states = {t["key"]: t["state"] for t in db.tasks(con, p["id"])}
    assert states == {"hard": "cancelled", "dep": "accepted", "hard-1": "accepted", "hard-2": "accepted"}
    dep = [t for t in db.tasks(con, p["id"]) if t["key"] == "dep"][0]
    assert json.loads(dep["depends"]) == ["hard-2"]
    hard = [t for t in db.tasks(con, p["id"]) if t["key"] == "hard"][0]
    assert hard["replans"] == 1 and "разбита на hard-1, hard-2" in hard["why"]
    assert executor.keys.count("hard") == 2                             # its own budget first, then the split


def test_split_failure_leaves_the_task_with_the_owner(env):
    con, p = env
    project.import_plan(con, p, {"acceptance_files": {"tests/acceptance/test_mul.py": MUL_TEST},
                                 "tasks": [dict(MUL_TASK, budget=1)]})
    orchestrator.run(con, "calc", executor=ByKey({}), log=lambda *_: None, planner_asker=Asker(["не знаю"]))
    t = db.tasks(con, p["id"])[0]
    assert t["state"] == "needs_owner" and t["replans"] == 0


def test_split_last_part_really_runs_the_original_test_and_is_not_accepted_while_it_fails(env):
    con, p = env
    project.import_plan(con, p, {
        "acceptance_files": {"tests/acceptance/test_hard.py": "from calc import power\n\n\ndef test_power():\n"
                                                             "    assert power(2, 10) == 1024\n"},
        "tasks": [{"key": "hard", "title": "степень", "goal": "power(a, n)", "files": ["calc.py"],
                   "accept": ["tests/acceptance/test_hard.py"], "budget": 1}]})
    split_plan = plan_text(
        [{"key": "hard-1", "title": "умножение", "goal": "mul(a, b)", "files": ["calc.py"], "budget": 1,
          "accept": ["tests/acceptance/test_hard_mul.py"]},
         {"key": "hard-2", "title": "степень через mul", "goal": "power(a, n)", "files": ["calc.py"], "budget": 1,
          "accept": ["tests/acceptance/test_hard.py"], "depends": ["hard-1"]}],
        {"tests/acceptance/test_hard_mul.py": MUL_TEST})
    with_mul = ADD + "\n\ndef mul(a, b):\n    return a * b\n"
    broken = with_mul + "\n\ndef power(a, n):\n    return 0\n"
    executor = ByKey({"hard": {"calc.py": broken}, "hard-1": {"calc.py": with_mul},
                      "hard-2": {"calc.py": broken}})
    orchestrator.run(con, "calc", executor=executor, log=lambda *_: None, planner_asker=Asker([split_plan]))
    states = {t["key"]: t["state"] for t in db.tasks(con, p["id"])}
    # the cancelled parent still lists test_hard.py; the last part must run it itself and fail on it
    assert states == {"hard": "cancelled", "hard-1": "accepted", "hard-2": "needs_owner"}
    hard2 = [t for t in db.tasks(con, p["id"]) if t["key"] == "hard-2"][0]
    feedback = db.attempts(con, hard2["id"])[0]["feedback"]
    assert "test_hard.py" in feedback and "test_hard_mul.py" not in feedback


def _red_recorder():
    calls = []

    def red_check(*args):
        calls.append(args)
        return []

    return calls, red_check


def _import_one(con, p, key, goal, accept):
    project.import_plan(con, p, {"acceptance_files": {accept: "def test_original():\n    assert False\n"},
                                 "tasks": [{"key": key, "title": key, "goal": goal, "files": ["calc.py"],
                                            "accept": [accept]}]})


def _divide(con, p, parent, cfg):
    """Split `parent` the way the program does: two parts, the last one keeps the parent's own acceptance tests."""
    own = "tests/acceptance/test_" + parent["key"].replace("-", "_") + "_part.py"
    tasks = [{"key": parent["key"] + "-1", "title": "Part", "goal": "Узкая цель", "files": ["calc.py"],
              "accept": [own]},
             {"key": parent["key"] + "-2", "title": "Finish", "goal": "Завершить часть", "files": ["calc.py"],
              "accept": parent["accept"], "depends": [parent["key"] + "-1"]}]
    asker = Asker([plan_text(tasks, {own: "def test_part():\n    assert False\n"})])
    planner.split(con, p, parent, cfg, asker=asker, red_check=lambda *a: [], log=lambda *_: None)
    return [orchestrator.task_dict(r) for r in db.tasks(con, p["id"]) if r["parent"] == parent["key"]]


def test_split_writes_the_original_goal_into_every_part_and_into_the_packet(env):
    con, p = env
    original = "  Общая цель владельца.\nСохранить все ограничения.  "
    _import_one(con, p, "origin", original, "tests/acceptance/test_origin_goal.py")
    cfg = cfg_of(p)
    parent = orchestrator.task_dict(db.tasks(con, p["id"])[0])
    children = _divide(con, p, parent, cfg)
    assert [c["key"] for c in children] == ["origin-1", "origin-2"]
    for child in children:
        assert child["parent_goal"] == original                       # word for word, spaces and newlines kept
        body = packet.build(child, orchestrator.effective(cfg, child), p["path"], [])
        common = body.split("## Общая цель", 1)[1].split("## Цель", 1)[0]
        assert parent["key"] in common and original in common
        assert body.index("## Общая цель") < body.index("## Цель")


def test_nested_split_parts_keep_the_same_original_goal(env):
    con, p = env
    original = "Цель всего дела: переписать калькулятор."
    _import_one(con, p, "big", original, "tests/acceptance/test_big_goal.py")
    cfg = cfg_of(p)
    parent = orchestrator.task_dict(db.tasks(con, p["id"])[0])
    children = _divide(con, p, parent, cfg)
    assert [c["parent_goal"] for c in children] == [original, original]
    grandchildren = _divide(con, p, children[0], cfg)
    assert [g["key"] for g in grandchildren] == ["big-1-1", "big-1-2"]
    # the parent's parent_goal, not its own narrow goal — and never a goal sent by the model
    assert [g["parent_goal"] for g in grandchildren] == [original, original]


def test_split_falls_back_to_the_first_ancestor_when_parent_goal_is_missing(env):
    con, p = env
    common = "Цель всего дела."
    project.import_plan(con, p, {
        "acceptance_files": {"tests/acceptance/test_old_root.py": "def test_root():\n    assert False\n",
                             "tests/acceptance/test_old_mid.py": "def test_mid():\n    assert False\n"},
        "tasks": [{"key": "root", "title": "Root", "goal": common, "files": ["calc.py"],
                   "accept": ["tests/acceptance/test_old_root.py"]},
                  {"key": "mid", "title": "Middle", "goal": "Узкая цель середины", "files": ["calc.py"],
                   "accept": ["tests/acceptance/test_old_mid.py"], "parent": "root"}]})
    mid = orchestrator.task_dict([r for r in db.tasks(con, p["id"]) if r["key"] == "mid"][0])
    assert mid["parent"] == "root" and mid["parent_goal"] == ""       # a record from before the column existed
    children = _divide(con, p, mid, cfg_of(p))
    assert all(c["parent_goal"] == common for c in children)          # the goal of the first ancestor
    body = packet.build(mid, orchestrator.effective(cfg_of(p), mid), p["path"], [])
    assert "## Общая цель" not in body                               # no empty section without the common goal


def test_parent_goal_survives_a_reconnect(env):
    con, p = env
    original = "Общая цель, пережившая переподключение."
    _import_one(con, p, "keep", original, "tests/acceptance/test_keep_goal.py")
    _divide(con, p, orchestrator.task_dict(db.tasks(con, p["id"])[0]), cfg_of(p))
    con.close()
    again = db.connect(conf.DB_PATH)
    rows = {r["key"]: r["parent_goal"] for r in db.tasks(again, p["id"])}
    assert rows["keep-1"] == original and rows["keep-2"] == original
    again.close()


def test_a_root_task_packet_has_no_common_goal_section(env):
    con, p = env
    _import_one(con, p, "root", "Цель корневой задачи.", "tests/acceptance/test_root_goal.py")
    task = orchestrator.task_dict(db.tasks(con, p["id"])[0])
    body = packet.build(task, orchestrator.effective(cfg_of(p), task), p["path"], [])
    assert "## Цель" in body and "## Общая цель" not in body


def test_parent_goal_migrates_an_old_base_and_keeps_the_tasks(env, tmp_path):
    import sqlite3

    old = tmp_path / "old_goal.db"
    con0 = sqlite3.connect(str(old))
    con0.execute("create table project(id integer primary key, name text, path text, created text, base text, "
                 "integration text, paused integer)")
    con0.execute("insert into project values (1,'calc','/tmp/calc','now','main','jc/integration',0)")
    con0.execute("create table task(id integer primary key, project_id integer, key text, title text, goal text, "
                 "accept text, files text, depends text, allow_deps integer, budget integer, state text, why text, "
                 "created text, updated text)")
    con0.execute("insert into task values (1,1,'t','t','g','[]','[]','[]',0,3,'ready','','now','now')")
    con0.execute("create table event(id integer primary key, at text, project_id integer, task_id integer, "
                 "attempt_id integer, kind text, data text)")
    con0.execute("insert into event values (1,'now',1,1,null,'state','{}')")
    con0.commit()
    con0.close()
    con1 = db.connect(str(old))
    row = dict(con1.execute("select * from task where id=1").fetchone())
    assert row["goal"] == "g" and row["parent_goal"] == "" and row["parent"] == ""
    assert con1.execute("select count(*) as n from event").fetchone()["n"] == 1
    con1.close()
    con2 = db.connect(str(old))                                     # opening it again adds nothing, loses nothing
    row2 = dict(con2.execute("select * from task where id=1").fetchone())
    assert row2["goal"] == "g" and row2["parent_goal"] == ""
    assert con2.execute("select count(*) as n from task").fetchone()["n"] == 1
    con2.close()


def test_acceptance_file_without_a_task_is_rejected_before_red_check(tmp_path):
    (tmp_path / "calc.py").write_text(ADD, encoding="utf-8")
    used, orphan = "tests/acceptance/test_add.py", "tests/acceptance/test_orphan.py"
    plan = {"tasks": [dict(MUL_TASK, key="add", accept=[used])],
            "acceptance_files": {used: ADD_TEST, orphan: "def test_orphan():\n    assert False\n"}}
    calls, red_check = _red_recorder()
    problems = planner.validate(plan, str(tmp_path), {"protected": []}, set(), red_check=red_check)
    assert any(orphan in p for p in problems)
    assert calls == []                                  # structural error stops before the red check
    del plan["acceptance_files"][orphan]                # the fix is to drop the unused file
    assert planner.validate(plan, str(tmp_path), {"protected": []}, set(), red_check=red_check) == []
    assert len(calls) == 1


def test_acceptance_file_shared_by_two_tasks_is_not_extra(tmp_path):
    (tmp_path / "calc.py").write_text(ADD, encoding="utf-8")
    shared = "tests/acceptance/test_add.py"
    plan = {"tasks": [{"key": "one", "goal": "первая", "files": ["calc.py"], "accept": [shared]},
                      {"key": "two", "goal": "вторая", "files": ["calc.py"], "accept": [shared]}],
            "acceptance_files": {shared: ADD_TEST}}
    calls, red_check = _red_recorder()
    assert planner.validate(plan, str(tmp_path), {"protected": []}, set(), red_check=red_check) == []
    assert len(calls) == 1


def test_accept_without_text_is_still_rejected(tmp_path):
    (tmp_path / "calc.py").write_text(ADD, encoding="utf-8")
    plan = {"tasks": [dict(MUL_TASK, key="add", accept=["tests/acceptance/test_missing.py"])],
            "acceptance_files": {}}
    calls, red_check = _red_recorder()
    problems = planner.validate(plan, str(tmp_path), {"protected": []}, set(), red_check=red_check)
    assert any("test_missing.py" in p and "acceptance_files" in p for p in problems)
    assert calls == []


def test_allow_green_checked_all_outcomes(env):
    con, p = env
    cfg = {"test": f'"{sys.executable}" -m pytest -q -p no:cacheprovider'}
    rel = "tests/acceptance/test_probe.py"
    cases = {
        "failed": ("def test_probe():\n    assert False\n", "rc=0"),
        "error": ("def test_probe(jc_missing_fixture):\n    pass\n", "rc=0"),
        "skipped": ("import pytest\n@pytest.mark.skip(reason='blocked')\ndef test_probe():\n    pass\n", "пропущен"),
        "xfail": ("import pytest\n@pytest.mark.xfail(reason='pending')\ndef test_probe():\n    assert False\n", "пропущен"),
        "import": ("import jc_missing_external_dependency\ndef test_probe():\n    pass\n", "ошибка сбора"),
        "empty": ("# empty\n", "rc=0"),
        "timeout": ("import time\ndef test_probe():\n    time.sleep(5)\n", "не уложились"),
    }
    for name, (body, marker) in cases.items():
        plan = {"tasks": [{"key": f"g{name}", "title": "g", "goal": "refactor", "files": ["calc.py"], "accept": [rel], "allow_green": True}],
                "acceptance_files": {rel: body}}
        cfg_case = dict(cfg)
        if name == "timeout":
            cfg_case["timeouts"] = {"red": 1}
        problems = planner.red(plan, p["path"], cfg_case)
        assert problems, name
        assert any(marker in x for x in problems), (name, problems)
    ok = {"tasks": [{"key": "gok", "title": "g", "goal": "refactor", "files": ["calc.py"], "accept": [rel], "allow_green": True}],
          "acceptance_files": {rel: "def test_probe():\n    assert True\n"}}
    assert planner.red(ok, p["path"], cfg) == []


def test_allow_green_import_true_false_default_and_direct_add(env):
    con, p = env
    rel = "tests/acceptance/test_green.py"
    body = "def test_green():\n    assert True\n"
    plan = {"tasks": [
        {"key": "g1", "title": "g1", "goal": "refactor", "files": ["calc.py"], "accept": [rel], "allow_green": True},
        {"key": "g2", "title": "g2", "goal": "refactor", "files": ["calc.py"], "accept": ["tests/acceptance/test_g2.py"], "allow_green": False},
    ], "acceptance_files": {rel: body, "tests/acceptance/test_g2.py": ADD_TEST}}
    ids = project.import_plan(con, p, plan)
    rows = {r["key"]: dict(db.task_row(con, i)) for r, i in zip(plan["tasks"], ids)}
    assert rows["g1"]["allow_green"] == 1
    assert rows["g2"]["allow_green"] == 0
    did = project.add_task(con, p, "direct", "direct", "direct", files=["calc.py"], accept=[rel], allow_green=True)
    assert dict(db.task_row(con, did))["allow_green"] == 1
    d0 = project.add_task(con, p, "direct0", "direct0", "direct0", files=["calc.py"], accept=[rel])
    assert dict(db.task_row(con, d0))["allow_green"] == 0


def test_allow_green_migration_old_schema_idempotent(env, tmp_path):
    import sqlite3

    old = tmp_path / "old.db"
    con0 = sqlite3.connect(str(old))
    con0.execute("create table project(id integer primary key, name text, path text, created text, base text, integration text, paused integer)")
    con0.execute("insert into project values (1,'calc','/tmp/calc','now','main','jc/integration',0)")
    con0.execute("create table task(id integer primary key, project_id integer, key text, title text, goal text, accept text, files text, depends text, allow_deps integer, budget integer, state text, why text, created text, updated text)")
    con0.execute("insert into task values (1,1,'t','t','g','[]','[]','[]',0,3,'ready','','now','now')")
    con0.execute("create table event(id integer primary key, at text, project_id integer, task_id integer, attempt_id integer, kind text, data text)")
    con0.execute("insert into event values (1,'now',1,1,null,'state','{}')")
    con0.commit()
    con0.close()
    con1 = db.connect(str(old))
    row = dict(con1.execute("select * from task where id=1").fetchone())
    assert row["allow_green"] == 0
    ev = con1.execute("select count(*) as n from event").fetchone()["n"]
    assert ev == 1
    con1.close()
    con2 = db.connect(str(old))
    row2 = dict(con2.execute("select * from task where id=1").fetchone())
    assert row2["allow_green"] == 0
    assert con2.execute("select count(*) as n from event").fetchone()["n"] == 1
    con2.close()


def test_kind_is_checked_by_validate_and_an_absent_one_means_feature(tmp_path):
    (tmp_path / "calc.py").write_text(ADD, encoding="utf-8")
    rel = "tests/acceptance/test_kind.py"
    body = "def test_kind():\n    assert False\n"

    def plan(**fields):
        return {"tasks": [{"key": "kindly", "goal": "goal", "files": ["calc.py"], "accept": [rel], **fields}],
                "acceptance_files": {rel: body}}

    calls, red_check = _red_recorder()
    cfg = {"protected": []}
    assert planner.validate(plan(), str(tmp_path), cfg, set(), red_check=red_check) == []
    for good in planner.KINDS:
        assert planner.validate(plan(kind=good), str(tmp_path), cfg, set(), red_check=red_check) == []
    for bad in ("invalid-kind", "", None, 12, [], {}, ["fix"]):
        problems = planner.validate(plan(kind=bad), str(tmp_path), cfg, set(), red_check=red_check)
        assert problems, bad
        assert any("kindly" in p and "kind" in p for p in problems), (bad, problems)
    assert len(calls) == 1 + len(planner.KINDS)          # structural errors stop before the red check


def _import_kind(con, p, key, kind):
    accept = "tests/acceptance/test_" + key + ".py"
    project.import_plan(con, p, {"acceptance_files": {accept: "def test_plain():\n    assert False\n"},
                                 "tasks": [{"key": key, "title": key, "goal": "goal", "files": ["calc.py"],
                                            "accept": [accept], "kind": kind}]})
    return orchestrator.task_dict(db.tasks(con, p["id"])[0])


def test_split_parts_inherit_the_parent_kind_and_keep_their_own(env):
    con, p = env
    parent = _import_kind(con, p, "typed", "fix")
    own = "tests/acceptance/test_typed_part.py"
    tasks = [{"key": "typed-1", "title": "Part", "goal": "Узкая цель", "files": ["calc.py"], "accept": [own]},
             {"key": "typed-2", "title": "Finish", "goal": "Завершить часть", "files": ["calc.py"],
              "accept": parent["accept"], "depends": ["typed-1"], "kind": "docs"}]
    asker = Asker([plan_text(tasks, {own: "def test_part():\n    assert False\n"})])
    keys = planner.split(con, p, parent, cfg_of(p), asker=asker, red_check=lambda *a: [], log=lambda *_: None)
    assert keys == ["typed-1", "typed-2"]
    assert {r["key"]: r["kind"] for r in db.tasks(con, p["id"])} == {"typed": "fix", "typed-1": "fix",
                                                                    "typed-2": "docs"}


def test_split_of_a_legacy_task_without_kind_gives_its_parts_feature(env):
    con, p = env
    parent = _import_kind(con, p, "legacy", "fix")
    con.execute("update task set kind='' where id=?", (parent["id"],))   # a record from before the type existed
    parent = orchestrator.task_dict(db.task_row(con, parent["id"]))
    assert parent["kind"] == ""
    assert [c["kind"] for c in _divide(con, p, parent, cfg_of(p))] == ["feature", "feature"]


def test_split_rejects_an_unknown_kind_named_by_a_part(env):
    con, p = env
    parent = _import_kind(con, p, "strict", "fix")
    own = "tests/acceptance/test_strict_part.py"
    tasks = [{"key": "strict-1", "title": "Part", "goal": "Узкая цель", "files": ["calc.py"], "accept": [own],
              "kind": "invalid-kind"},
             {"key": "strict-2", "title": "Finish", "goal": "Завершить часть", "files": ["calc.py"],
              "accept": parent["accept"], "depends": ["strict-1"]}]
    asker = Asker([plan_text(tasks, {own: "def test_part():\n    assert False\n"})])
    with pytest.raises(planner.PlanError):
        planner.split(con, p, parent, cfg_of(p), asker=asker, red_check=lambda *a: [], log=lambda *_: None)
    assert any("неизвестный тип задачи" in call[2] for call in asker.calls[1:])   # the problem went back to the model
    assert {r["key"]: r["state"] for r in db.tasks(con, p["id"])} == {"strict": "ready"}


SETTING_FIELDS = ("models", "budget", "per_model", "allow_deps")


def _import_settings(con, p, key, **fields):
    accept = "tests/acceptance/test_" + key + ".py"
    project.import_plan(con, p, {"acceptance_files": {accept: "def test_original():\n    assert False\n"},
                                 "tasks": [{"key": key, "title": key, "goal": "Owner goal", "files": ["calc.py"],
                                            "accept": [accept], **fields}]})
    return orchestrator.task_dict(next(r for r in db.tasks(con, p["id"]) if r["key"] == key))


def _split_with_settings(con, p, parent, cfg, supplied):
    """Split the parent into two parts carrying the model's (wrong) execution settings; red_check records a copy."""
    own = "tests/acceptance/test_" + parent["key"].replace("-", "_") + "_part.py"
    parts = [dict({"key": parent["key"] + "-1", "title": "Part", "goal": "Part", "files": ["calc.py"],
                   "accept": [own]}, **supplied),
             dict({"key": parent["key"] + "-2", "title": "Finish", "goal": "Finish", "files": ["calc.py"],
                   "accept": parent["accept"], "depends": [parent["key"] + "-1"]}, **supplied)]
    seen = []

    def red_check(plan, wt, checked_cfg):
        seen.append(deepcopy(plan))
        return []

    asker = Asker([plan_text(parts, {own: "def test_part():\n    assert False\n"})])
    planner.split(con, p, parent, cfg, asker=asker, red_check=red_check, log=lambda *_: None)
    children = [orchestrator.task_dict(r) for r in db.tasks(con, p["id"]) if r["parent"] == parent["key"]]
    return children, seen


def _assert_parent_contract(parent, children, seen):
    assert len(children) == 2 and seen, "the normalized plan must reach red_check"
    for checked in seen:
        for child in checked["tasks"]:
            for field in SETTING_FIELDS:
                assert child.get(field) == parent[field], ("red_check", field, child.get(field), parent[field])
    for child in children:
        for field in SETTING_FIELDS:
            assert child[field] == parent[field], ("stored", field, child[field], parent[field])


def test_split_conflicting_execution_settings_are_replaced_by_the_parent_contract(env):
    con, p = env
    cfg = cfg_of(p)
    for case, (parent_deps, model_deps) in enumerate(((True, False), (False, True))):
        parent = _import_settings(con, p, "conflict" + str(case), models=["owner/model"], budget=3, per_model=2,
                                  allow_deps=parent_deps)
        children, seen = _split_with_settings(con, p, parent, cfg, {
            "models": ["other/model"], "budget": 9, "per_model": 8, "allow_deps": model_deps})
        assert [c["key"] for c in children] == ["conflict" + str(case) + "-1", "conflict" + str(case) + "-2"]
        _assert_parent_contract(parent, children, seen)


def test_split_missing_execution_settings_are_taken_from_the_parent(env):
    con, p = env
    parent = _import_settings(con, p, "missing", models=["owner/model"], budget=4, per_model=2, allow_deps=True)
    children, seen = _split_with_settings(con, p, parent, cfg_of(p), {})
    _assert_parent_contract(parent, children, seen)


def test_split_malformed_execution_settings_are_ignored_not_rejected(env):
    con, p = env
    parent = _import_settings(con, p, "malformed", models=["owner/model"], budget=5, per_model=2, allow_deps=False)
    children, seen = _split_with_settings(con, p, parent, cfg_of(p), {
        "models": 42, "budget": "invalid", "per_model": {}, "allow_deps": "not-a-bool"})
    _assert_parent_contract(parent, children, seen)


def test_split_keeps_an_empty_parent_models_list_and_project_model_inheritance(env):
    con, p = env
    cfg = cfg_of(p)
    parent = _import_settings(con, p, "nomodels", models=[], budget=6, per_model=3, allow_deps=False)
    assert parent["models"] == []
    children, seen = _split_with_settings(con, p, parent, cfg, {
        "models": ["unwanted/model"], "budget": 1, "per_model": 1, "allow_deps": True})
    _assert_parent_contract(parent, children, seen)
    for child in children:
        assert child["models"] == []
        assert orchestrator.effective(cfg, child)["models"] == orchestrator.effective(cfg, parent)["models"]
        assert orchestrator.effective(cfg, child)["models"] == conf.resolve_models(cfg["models"])
