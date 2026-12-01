"""The switch of 1.12.2026 (owner: «немедленно перестроить JARVIS Code на максимально эффективную бесплатную
разработку»): local slots, models at their limit skipped by every task, the batch executor, the owner's Telegram,
the console notes for ChatGPT and the JARVIS panel."""
import json
import os
import sys
import urllib.error
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from jarvis_code import autopilot, batch, conf, console, context, db, notify, orchestrator  # noqa: E402
from jarvis_code.tests.test_jarvis_code import ADD, GOOD_ADD, Fake, env, make  # noqa: E402,F401


def test_a_model_at_its_limit_is_skipped_by_the_next_tasks(env):
    con, tmp = env
    a = dict(ADD)
    b = {"key": "two", "title": "два", "goal": "two()", "files": ["two.py"], "accept": []}
    p = make(con, tmp, [a, b], accept={"tests/acceptance/test_add.py":
                                       "from calc import add\n\ndef test_add():\n    assert add(2, 3) == 5\n"})
    cfg = conf.load_project_config(p["path"], p["name"])
    first = Fake({"error": "Free usage limit reached", "quota": True}, {"calc.py": GOOD_ADD})
    tasks = db.tasks(con, p["id"])
    orchestrator.attempt(con, p, cfg, tasks[0], executor=first, log=lambda *_: None)
    assert first.models == ["m1"]
    assert orchestrator.quota_resting(con, p["id"]) == {"m1"}
    second = Fake({"two.py": "def two():\n    return 2\n"})
    orchestrator.attempt(con, p, conf.load_project_config(p["path"], p["name"]), tasks[1], executor=second,
                         log=lambda *_: None)
    assert second.models == ["m2"]                      # m1 rests: the other task does not try it first


def test_the_owners_first_task_is_taken_first(env):
    con, tmp = env
    b = {"key": "b", "title": "b", "goal": "b", "files": ["b.py"], "accept": []}
    c = {"key": "c", "title": "c", "goal": "c", "files": ["c.py"], "accept": []}
    p = make(con, tmp, [b, c], accept={})
    con.execute("update task set prio=1 where key='c'")
    assert orchestrator.next_task(con, p)["key"] == "c"


def test_a_local_slot_has_its_own_lock_and_runs_here(env, monkeypatch):
    con, tmp = env
    p = make(con, tmp, [ADD], accept={"tests/acceptance/test_add.py":
                                      "from calc import add\n\ndef test_add():\n    assert add(2, 3) == 5\n"})
    locks = []
    real = orchestrator.lock
    monkeypatch.setattr(orchestrator, "lock", lambda name, slot="": locks.append(slot) or real(name, slot))
    fake = Fake({"calc.py": GOOD_ADD})
    summary = orchestrator.run(con, p["name"], executor=fake, slot="local2", log=lambda *_: None)
    assert locks == ["local2"] and fake.models == ["m1"] and summary["by_state"] == {"accepted": ["add"]}
    assert db.attempts(con, db.tasks(con, p["id"])[0]["id"])[0]["worker"] == ""        # executed here


def test_the_autopilot_keeps_the_local_slots(env, monkeypatch):
    con, tmp = env
    b = {"key": "b", "title": "b", "goal": "b", "files": ["b.py"], "accept": []}
    c = {"key": "c", "title": "c", "goal": "c", "files": ["c.py"], "accept": []}
    make(con, tmp, [ADD, b, c], accept={})
    spawned = []
    autopilot.local_slots({"demo": {"live": str(tmp)}}, 3, lambda args, root: spawned.append(args) or 1, [])
    assert [a[3] for a in spawned] == ["local2", "local3"] and all(a[:2] == ["run", "demo"] for a in spawned)
    con.execute("update project set paused=1")
    spawned.clear()
    autopilot.local_slots({"demo": {"live": str(tmp)}}, 3, lambda args, root: spawned.append(args) or 1, [])
    assert spawned == []                                 # a paused project gets no slots


class Resp:
    def __init__(self, data):
        self.data = data

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return json.dumps(self.data).encode("utf-8")


def test_the_batch_executor_writes_whole_files_from_one_answer(tmp_path):
    import subprocess
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "calc.py").write_text("def add(a, b):\n    pass\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "calc.py"], check=True)
    sent = []

    def opener(req, timeout=0):
        sent.append(json.loads(req.data.decode("utf-8")))
        assert req.headers["X-icg-privacy"] == "any"
        return Resp({"model": "qwen", "usage": {"total_tokens": 99}, "choices": [{"message": {"content":
                     "=== FILE: calc.py ===\ndef add(a, b):\n    return a + b\n=== END ===\nГотово."}}]})
    res = batch.execute(str(tmp_path), "Задача: add в calc.py", "batch/smart", "t", 600, e={"JC_PRIVACY": "any"},
                        opener=opener)
    assert res["finished"] and not res["error"] and res["tokens"] == 99 and res["model"] == "batch/smart"
    assert (tmp_path / "calc.py").read_text(encoding="utf-8") == "def add(a, b):\n    return a + b\n"
    prompt = sent[0]["messages"][0]["content"]
    assert sent[0]["model"] == "smart" and "def add(a, b):\n    pass" in prompt       # the file went with the task

    def outside(req, timeout=0):
        return Resp({"choices": [{"message": {"content": "=== FILE: ../evil.py ===\nx\n=== END ==="}}]})
    assert "вне проекта" in batch.execute(str(tmp_path), "calc.py", "batch/smart", "t", 600, opener=outside)["error"]
    assert not (tmp_path.parent / "evil.py").exists()

    def limit(req, timeout=0):
        raise urllib.error.HTTPError(req.full_url, 429, "limit", {}, None)
    assert batch.execute(str(tmp_path), "calc.py", "batch/smart", "t", 600, opener=limit)["quota"]

    def prose(req, timeout=0):
        return Resp({"choices": [{"message": {"content": "Я бы сделал так…"}}]})
    assert "без блоков" in batch.execute(str(tmp_path), "calc.py", "batch/smart", "t", 600, opener=prose)["error"]


def test_telegram_gets_events_in_batches_and_keeps_them_on_failure(env):
    sent = []
    notify.post("demo: add: попытка 1, исполнитель m1")
    assert notify.flush(sender=lambda t: sent.append(t) or True, now=1000.0)
    assert "попытка 1, исполнитель m1" in sent[0] and sent[0].startswith("JARVIS Code")
    notify.post("demo: add: принято")
    assert not notify.flush(sender=lambda t: sent.append(t) or True, now=1030.0)    # within a minute: waits
    assert not notify.flush(sender=lambda t: False, now=1100.0)                      # failed: kept
    assert notify.flush(sender=lambda t: sent.append(t) or True, now=1200.0) and "принято" in sent[-1]
    lines = []
    log = notify.tee(lines.append, "demo")
    log("сервер OpenCode: http://127.0.0.1:1")
    log("add: не принято — тесты не прошли")
    box = Path(conf.PROFILE, "notify-outbox.txt").read_text(encoding="utf-8")
    assert "не принято" in box and "сервер OpenCode" not in box and len(lines) == 2


def test_the_console_shows_the_state_and_takes_pause_and_priorities(env, monkeypatch):
    con, tmp = env
    b = {"key": "b", "title": "b", "goal": "b", "files": ["b.py"], "accept": []}
    make(con, tmp, [ADD, b], accept={})
    vault = tmp / "vault"
    vault.mkdir()
    monkeypatch.setattr(context, "VAULT", str(vault))
    Path(conf.PROFILE, "autopilot.json").write_text(json.dumps({"console": "Проекты/JARVIS Code"}), encoding="utf-8")
    ctl = console.tick({"demo": {}}, log=lambda *_: None, con=con)
    note = vault / "Проекты" / "JARVIS Code"
    assert ctl == {"pause": False, "slots": 3, "first": []} and (note / console.CONTROL_NOTE).exists()
    state = (note / console.STATE_NOTE).read_text(encoding="utf-8")
    assert "| add |" in state and "Управляющий цикл" in state and "Воркеры JARVIS Network" in state
    (note / console.CONTROL_NOTE).write_text("---\npause: да\nslots: 9\nfirst: [b]\n---\n", encoding="utf-8")
    ctl = console.tick({"demo": {}}, log=lambda *_: None, con=con)
    assert ctl["slots"] == console.MAX_SLOTS
    assert db.project(con, "demo")["paused"] == 1 and orchestrator.next_task(con, db.project(con, "demo")) is not None
    assert {t["key"]: t["prio"] for t in db.tasks(con, db.project(con, "demo")["id"])} == {"add": 0, "b": 1}
    con.execute("update project set paused=0")                     # `jarvis-code resume` from the command line
    console.tick({"demo": {}}, log=lambda *_: None, con=con)
    assert db.project(con, "demo")["paused"] == 0                  # the unchanged note does not pause it again
    with open(note / console.CONTROL_NOTE, "a", encoding="utf-8") as f:   # ChatGPT appends: the last line wins
        f.write("\nfirst: [add]\nslots: 2\n")
    assert console.tick({"demo": {}}, log=lambda *_: None, con=con)["slots"] == 2
    assert {t["key"]: t["prio"] for t in db.tasks(con, db.project(con, "demo")["id"])} == {"add": 1, "b": 0}
