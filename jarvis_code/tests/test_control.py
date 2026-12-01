"""The control loop: the program walks the states, fake leaders and a fake navigator only answer."""
import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from jarvis_code import autopilot, conf, context, control, db, navigator, planner, project  # noqa: E402
from jarvis_code.tests.test_jarvis_code import ADD, env, make  # noqa: E402,F401

STUDY = {"analysis": "понял", "plan": "1) функция mul 2) тест", "constraints": ["не трогать add"],
         "questions": ["нужны ли отрицательные?"], "to_navigator": "Цель: mul. План: …", "next_step": "совет"}
REVISE = {"plan": "1) mul 2) тесты с отрицательными", "accepted": ["отрицательные"], "rejected": [],
          "to_navigator": "Принял отрицательные. Согласен?"}
AGREE = "Хорошо.\nВЕРДИКТ: согласен\nЗАМЕЧАНИЯ: нет\nПРЕДЛОЖЕНИЕ: нет"
DISAGREE = "ВЕРДИКТ: не согласен\nЗАМЕЧАНИЯ: 1) нет отрицательных\nПРЕДЛОЖЕНИЕ: добавить"


def block(d):
    return "```json\n" + json.dumps(d, ensure_ascii=False) + "\n```"


class Leaders:
    """Answers by step; models in `down` fail like a spent quota."""

    def __init__(self, review=None, down=()):
        self.review, self.down, self.calls = review or {"done": True, "summary": "готово"}, set(down), []

    def __call__(self, model, prompt, wt, timeout, e, system):
        self.calls.append((model, prompt.splitlines()[0]))
        assert "руководитель разработки" in system
        if model in self.down:
            raise RuntimeError("429 Free usage limit reached")
        if prompt.startswith("# Шаг: изучение"):
            return block(STUDY)
        if prompt.startswith("# Шаг: ответ штурману"):
            return block(REVISE)
        if prompt.startswith("# Шаг: разбор"):
            return block(self.review)
        raise AssertionError(prompt[:80])


class Navigator:
    def __init__(self, *answers, fail=False):
        self.answers, self.fail, self.sent = list(answers), fail, []

    def __call__(self, text, thread, timeout):
        self.sent.append((text, thread))
        if self.fail:
            raise navigator.Unavailable("ChatGPT просит войти: войти может только владелец")
        return {"text": self.answers.pop(0), "thread": "https://chatgpt.com/c/1"}


@pytest.fixture
def loop(env, monkeypatch, tmp_path):
    con, tmp = env
    p = make(con, tmp, [ADD])
    vault = tmp_path / "vault"
    (vault / "Проекты" / "local-ai").mkdir(parents=True)
    monkeypatch.setattr(context, "VAULT", str(vault))
    monkeypatch.setattr(control, "discover_models", lambda: [])

    def fake_make(con_, prow, request, cfg, **kw):
        fake_make.requests.append(request)
        n = len(fake_make.requests)
        return {"id": f"d{n}", "planner": "fake", "plan": {"tasks": [{"key": f"t{n}"}]}}
    fake_make.requests = []

    def fake_approve(con_, prow, draft_id):
        project.add_task(con_, prow, "t" + draft_id[1:], "задача", "goal", ["calc.py"], [])
        return {}
    monkeypatch.setattr(planner, "make", fake_make)
    monkeypatch.setattr(planner, "approve", fake_approve)
    d = Path(autopilot.backlog_dir("demo"))
    d.mkdir(parents=True)
    (d / "001-mul.md").write_text("Сделать mul(a, b)", encoding="utf-8")
    return con, p, vault, fake_make


def states(con, p):
    return {r["key"]: r["state"] for r in db.tasks(con, p["id"])}


def test_a_goal_goes_from_backlog_through_consensus_to_done(loop):
    con, p, vault, fake_make = loop
    leaders, nav = Leaders(review={"done": True, "summary": "mul готова",
                                   "lessons": [{"kind": "check", "text": "тесты без отрицательных повторяются"},
                                               {"kind": "memory", "text": "mul — в calc.py"}]}), \
        Navigator(DISAGREE, AGREE)
    assert control.tick("demo", leaders, nav, con=con) == "waiting"         # the executors work: no tokens spent
    st = control.load("demo")
    assert st["phase"] == "executing" and st["tasks"] == ["t1"]
    assert st["plan"] == REVISE["plan"]                                   # the navigator's remark is in the plan
    assert any("согласовано со штурманом (раунд 2)" in d for d in st["decisions"])
    assert nav.sent[0][0].startswith(navigator.BRIEF) and nav.sent[1][1] == "https://chatgpt.com/c/1"
    assert "отрицательными" in fake_make.requests[0] and "не трогать add" in fake_make.requests[0]
    assert control.tick("demo", leaders, nav, con=con) == "waiting"         # still open: nobody is asked
    calls = len(leaders.calls)
    con.execute("update task set state='accepted' where key='t1'")
    assert control.tick("demo", leaders, nav, con=con) == "idle"
    assert len(leaders.calls) == calls + 1
    st = control.load("demo")
    assert st["phase"] == "idle" and st["goals_done"][-1]["id"] == "001-mul.md"
    kaizen = list(Path(autopilot.backlog_dir("jc-self")).glob("kaizen-*.md"))
    assert len(kaizen) == 1 and "отрицательных повторяются" in kaizen[0].read_text(encoding="utf-8")
    note = (vault / "Проекты" / "local-ai" / "Управление JARVIS Code — demo.md").read_text(encoding="utf-8")
    for section in ("## Цель", "## План", "## Прогресс", "## Решения", "## Ограничения", "## Ошибки",
                    "## Открытые вопросы", "## Следующий шаг"):
        assert section in note
    assert "mul — в calc.py" in note


def test_a_spent_leader_hands_over_and_takes_back_at_the_next_step():
    st = control.fresh()
    st["leaders"] = ["a/strong", "b/weak"]
    leaders = Leaders(down={"a/strong"})
    assert control.lead(st, "# Шаг: изучение\n…", ".", leaders, None, 1000.0) == STUDY
    assert st["leader"] == "b/weak" and st["cooldown"]["a/strong"] > 1000
    assert [m for m, _ in leaders.calls] == ["a/strong", "b/weak"]
    leaders.down.clear()                                                  # its quota is back
    control.lead(st, "# Шаг: изучение\n…", ".", leaders, None, 1000.0 + 60)
    assert st["leader"] == "b/weak"                                       # still resting: the weak one goes on
    control.lead(st, "# Шаг: изучение\n…", ".", leaders, None, 1000.0 + control.LIMITS["cooldown"] + 1)
    assert st["leader"] == "a/strong"
    assert [d.split(" — ", 1)[1] for d in st["decisions"]] == ["руководство: начало → b/weak",
                                                                "руководство: b/weak → a/strong"]


def test_no_leader_keeps_the_state_and_resumes_later(loop):
    con, p, vault, _ = loop
    down = Leaders(down=set(control.DEFAULT_LEADERS))
    assert control.tick("demo", down, Navigator(AGREE), con=con, now_fn=lambda: 5000.0) == "no_leader"
    st = control.load("demo")
    assert st["phase"] == "study" and st["goal"]["id"] == "001-mul.md" and st["waiting"]
    assert control.tick("demo", Leaders(), Navigator(AGREE), con=con,
                        now_fn=lambda: 5000.0 + control.LIMITS["cooldown"] + 1) == "waiting"
    assert control.load("demo")["phase"] == "executing"


def test_without_the_navigator_the_leader_decides_and_the_question_stays_open(loop):
    con, p, vault, _ = loop
    assert control.tick("demo", Leaders(), Navigator(fail=True), con=con) == "waiting"
    st = control.load("demo")
    assert any("решено без штурмана" in d and "войти" in d for d in st["decisions"])
    assert any("сверить со штурманом: план" in q for q in st["open_questions"])
    assert st["navigator"]["until"] > 0


def test_review_budgets_are_the_programs_not_the_models(loop):
    con, p, vault, _ = loop
    retry = {"done": False, "summary": "t1 не вышла", "actions": [{"type": "retry", "task": "t1", "brain": ["m3"]},
                                                                  {"type": "retry", "task": "add"}]}
    leaders = Leaders(review=retry)
    control.tick("demo", leaders, Navigator(AGREE), con=con)
    con.execute("update task set state='needs_owner' where key='t1'")
    assert control.tick("demo", leaders, Navigator(AGREE), con=con) == "waiting"
    assert states(con, p)["t1"] == "ready" and states(con, p)["add"] == "ready"     # another goal's task untouched
    row = con.execute("select models from task where key='t1'").fetchone()
    assert json.loads(row["models"]) == ["m3"]
    con.execute("update task set state='needs_owner' where key='t1'")
    assert control.tick("demo", leaders, Navigator(AGREE), con=con) == "idle"      # the second retry is refused
    st = control.load("demo")
    assert states(con, p)["t1"] == "needs_owner"
    assert any("повтор t1 не дан" in d for d in st["decisions"])
    assert any("закрыта недостигнутой" in q for q in st["open_questions"])


def test_planning_waits_while_a_run_holds_the_project(loop):
    con, p, vault, fake_make = loop
    Path(conf.LOCK_DIR).mkdir(parents=True, exist_ok=True)
    Path(conf.LOCK_DIR, "demo.lock").write_text(str(os.getpid()), encoding="utf-8")
    assert control.tick("demo", Leaders(), Navigator(AGREE), con=con) == "busy"
    assert control.load("demo")["phase"] == "planning" and fake_make.requests == []


class FakeBrowser:
    """The page as the adapter sees it: states in order; records the tools it was asked for."""

    def __init__(self, states):
        self.states, self.tools, self.closed = list(states), [], False

    def tool(self, name, args, timeout=90):
        self.tools.append((name, args.get("action") or args.get("key") or ""))
        if name == "browser_press_key":
            raise navigator.Unavailable("browser_press_key: Timeout 30000ms exceeded")   # as seen live 30.11
        return "ok"

    def js(self, function, timeout=60):
        if "insertText" in function:
            return {"ok": True}
        return self.states.pop(0) if len(self.states) > 1 else self.states[0]

    def close(self):
        self.closed = True


def test_navigator_waits_for_the_whole_answer_and_never_passes_a_check(monkeypatch):
    monkeypatch.setattr(navigator.time, "sleep", lambda s: None)
    base = {"url": "https://chatgpt.com/c/9", "composer": True, "login": False, "check": False, "busy": False}
    fb = FakeBrowser([dict(base, n=1, last="старый ответ"), dict(base, n=1, last="старый ответ"),
                      dict(base, n=2, last="Думаю"), dict(base, n=2, last="Думаю…\nВЕРДИКТ: не согласен\nПРЕДЛОЖЕНИЕ: x"),
                      dict(base, n=2, last="Думаю…\nВЕРДИКТ: не согласен\nПРЕДЛОЖЕНИЕ: x")])
    ans = navigator.ask("вопрос", "https://chatgpt.com/c/9", 60, browser_factory=lambda: fb)
    assert ans == {"text": "Думаю…\nВЕРДИКТ: не согласен\nПРЕДЛОЖЕНИЕ: x", "thread": "https://chatgpt.com/c/9"}
    assert navigator.verdict(ans["text"]) == "disagree" and fb.closed
    assert ("browser_tabs", "close") in fb.tools
    for flag, word in (("login", "войти"), ("check", "не робот")):
        fb = FakeBrowser([dict(base, n=0, last="", **{flag: True})])
        with pytest.raises(navigator.Unavailable, match=word):
            navigator.ask("вопрос", "", 60, browser_factory=lambda: fb)
        assert fb.closed and not any(t[0] == "browser_press_key" for t in fb.tools)


def test_a_public_repository_goes_to_the_navigator_as_a_link(loop, monkeypatch):
    """Owner, 1.12.2026: «ChatGPT умеет читать публичные репозитории на GitHub… можно давать ссылку на GitHub, и это
    будет лучше, чем закидывать ему архив каждый раз»: the first message of a consultation names the public
    repository at the commit ChatGPT will see; later rounds do not repeat it; a private one is never linked."""
    con, p, vault, fake_make = loop
    seen = []

    def fake_public(path):
        seen.append(path)
        return {"url": "https://github.com/o/r", "branch": "main", "commit": "abcdef1234",
                "link": "https://github.com/o/r/tree/abcdef1234"}
    monkeypatch.setattr(navigator, "public_repo", fake_public)
    leaders, nav = Leaders(), Navigator(DISAGREE, AGREE)
    control.tick("demo", leaders, nav, con=con)
    assert seen and os.path.normcase(seen[0]) == os.path.normcase(p["path"])
    first, second = nav.sent[0][0], nav.sent[1][0]
    assert first.startswith(navigator.BRIEF) and "https://github.com/o/r/tree/abcdef1234" in first
    assert "коммит abcdef12" in first and "github.com" not in second


def test_only_a_public_github_repository_is_linked(tmp_path):
    import subprocess as sp
    sp.run(["git", "init", "-q", str(tmp_path)], check=True)
    calls = []

    class Resp:
        def __init__(self, data):
            self.data = data

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return json.dumps(self.data).encode("utf-8")

    def opener(req, timeout=0):
        calls.append(req.full_url)
        if req.full_url.endswith("/commits/main"):
            return Resp({"sha": "abc123"})
        return Resp({"private": False, "default_branch": "main", "html_url": "https://github.com/o/r"})

    assert navigator.public_repo(str(tmp_path), opener) == {} and not calls        # no remote — no request
    sp.run(["git", "-C", str(tmp_path), "remote", "add", "origin", "C:/work/local-ai"], check=True)
    assert navigator.public_repo(str(tmp_path), opener) == {} and not calls        # not GitHub — no request
    sp.run(["git", "-C", str(tmp_path), "remote", "set-url", "origin", "git@github.com:o/r.git"], check=True)
    assert navigator.public_repo(str(tmp_path), opener)["link"] == "https://github.com/o/r/tree/abc123"
    assert calls[0] == "https://api.github.com/repos/o/r"

    def private(req, timeout=0):
        return Resp({"private": True, "default_branch": "main"})
    assert navigator.public_repo(str(tmp_path), private) == {}

    def offline(req, timeout=0):
        raise OSError("нет сети")
    assert navigator.public_repo(str(tmp_path), offline) == {} and navigator.repo_line({}) == ""
