"""Orders from the board in JARVIS memory: a card becomes a goal of the control loop once, the result goes back."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from jarvis_code import autopilot, control, db, gitops, orders, project  # noqa: E402
from jarvis_code.tests.test_control import AGREE, Leaders, Navigator, loop  # noqa: E402,F401
from jarvis_code.tests.test_jarvis_code import env  # noqa: E402,F401

TEXT = ("Добавь в calc.py функцию mul(a, b) и тест на отрицательные числа. add не трогать. "
        "Проверка: pytest зелёный.")


def card(vault: Path, title: str, status="Новое", tags=("demo",), text=TEXT, extra="", crlf=False) -> Path:
    folder = vault / "Проекты" / "JARVIS Code" / "Поручения"
    folder.mkdir(parents=True, exist_ok=True)
    head = [f"status: {status}", "created: 2026-12-01", "pos: 10", "author: ChatGPT"] + \
        (["tags:"] + [f"  - {t}" for t in tags] if tags else []) + ([extra] if extra else [])
    body = "---\n" + "\n".join(head) + "\n---\n\n" + text + "\n\n_Записал 2026-12-01 12:00, ChatGPT._\n"
    path = folder / f"{title}.md"
    path.write_bytes((body.replace("\n", "\r\n") if crlf else body).encode("utf-8"))
    return path


def props(path: Path) -> dict:
    return orders.parse(path.read_bytes())[3]


def backlog(name="demo") -> list:
    d = Path(autopilot.backlog_dir(name))
    return sorted(p.name for p in d.glob("*.md")) if d.is_dir() else []


def test_a_new_card_becomes_the_first_goal_of_its_project_once(loop):
    _, _, vault, _ = loop
    c = card(vault, "Умножение")
    assert orders.intake(["demo"], {"demo": "010-работа.md"}) == ["Умножение: взято в demo"]
    names = backlog()
    order = next(n for n in names if n.startswith(orders.PREFIX))
    assert names[0] == order and autopilot.next_request("demo").endswith(order)     # before the backlog's own goals
    goal = Path(autopilot.backlog_dir("demo"), order).read_text(encoding="utf-8")
    assert "Поручение с доски: Умножение" in goal and "mul(a, b)" in goal and "поручил: ChatGPT" in goal
    assert "Записал" not in goal and "не меняются настройки, ключи, автопилот" in goal
    p = props(c)
    assert p["status"] == "Взято" and p["jc_goal"] == order and p["jc_project"] == "demo"
    assert p["author"] == "ChatGPT" and p["tags"] == ["demo"]                          # the card's own properties stay
    body = c.read_text(encoding="utf-8")
    assert "целей перед ней в очереди: 0; сейчас в работе цель 010-работа.md" in body
    assert orders.intake(["demo"]) == [] and backlog() == names                         # the next tick: nothing new


def test_a_card_moved_back_is_not_done_twice_and_a_copy_is_refused(loop):
    _, _, vault, _ = loop
    c = card(vault, "Умножение")
    orders.intake(["demo"])
    before = backlog()
    text = c.read_text(encoding="utf-8").replace("status: Взято", "status: Новое")
    c.write_text(text, encoding="utf-8", newline="\n")                                  # the owner drags it back
    assert orders.intake(["demo"]) == ["Умножение: повтор не взят"]
    assert props(c)["status"] == "Взято" and "второй раз не выполняю" in c.read_text(encoding="utf-8")
    copy = card(vault, "Умножение 1")                                                   # Obsidian's copy of a card
    assert orders.intake(["demo"]) == ["Умножение 1: такое же уже есть"]
    assert props(copy)["status"] == "Ждёт владельца" and "[[Проекты/JARVIS Code/Поручения/Умножение]]" in \
        copy.read_text(encoding="utf-8")
    assert backlog() == before


def test_a_card_without_its_project_waits_for_the_owner_and_is_taken_after_the_fix(loop):
    _, _, vault, _ = loop
    none, other, two = card(vault, "Без метки", tags=()), card(vault, "Чужая", tags=("point",), text=TEXT + " 2"), \
        card(vault, "Две", tags=("demo", "icg"), text=TEXT + " 3")
    done = orders.intake(["demo", "icg"])
    assert sorted(done) == sorted(["Без метки: нет метки проекта", "Чужая: метка не проект JARVIS Code: point",
                                   "Две: меток проекта несколько: demo, icg"])
    for c in (none, other, two):
        assert props(c)["status"] == "Ждёт владельца"
        assert "Проекты, которые я веду: demo, icg" in c.read_text(encoding="utf-8")
    assert backlog() == ["001-mul.md"]
    fixed = other.read_text(encoding="utf-8").replace("status: Ждёт владельца", "status: Новое") \
        .replace("  - point", "  - demo")
    other.write_text(fixed, encoding="utf-8", newline="\n")
    assert orders.intake(["demo", "icg"]) == ["Чужая: взято в demo"]


def test_the_card_keeps_its_line_endings_and_is_not_overwritten_after_a_concurrent_edit(loop, tmp_path):
    _, _, vault, _ = loop
    c = card(vault, "Умножение", crlf=True, extra="due: 2026-12-05")
    orders.intake(["demo"])
    raw = c.read_bytes()
    assert b"\r\n" in raw and b"\n" not in raw.replace(b"\r\n", b"")
    assert props(c)["due"] == "2026-12-05" and props(c)["status"] == "Взято"
    assert not orders.write_card(str(c), b"what I read before", b"new")                  # changed since: refused
    assert c.read_bytes() == raw and not Path(str(c) + ".jc-tmp").exists()


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout.strip()


def accept_with_gates(con, p, key):
    t = con.execute("select id from task where project_id=? and key=?", (p["id"], key)).fetchone()
    con.execute("insert into attempt(task_id, n, model, branch, worktree, base_commit, started, finished, outcome, gates) "
                "values (?, 1, 'm1', 'b', 'w', 'x', '2026-12-01', '2026-12-01', 'accepted', ?)",
                (t["id"], json.dumps({"g0": [], "g1": [], "g2": [], "g3": {"verdict": "accept", "model": "r1/x"}})))
    con.execute("update task set state='accepted' where id=?", (t["id"],))


def test_an_order_goes_through_the_loop_and_its_result_is_ready_for_an_audit(loop):
    con, p, vault, fake_make = loop
    c = card(vault, "Умножение")
    leaders = Leaders(review={"done": True, "summary": "mul и тест на отрицательные готовы"})
    assert control.tick("demo", leaders, Navigator(AGREE), con=con) == "waiting"
    st = control.load("demo")
    assert st["goal"]["id"].startswith(orders.PREFIX) and st["goal"]["order"].endswith("Умножение.md")
    assert "Поручение с доски: Умножение" in fake_make.requests[0]                       # the planner got the order
    assert "начал работу" in c.read_text(encoding="utf-8") and props(c)["status"] == "Взято"
    repo = p["path"]                       # merge «owner»: accepted work lives on the integration branch
    integ = gitops.ensure_integration(repo, p["base"], p["integration"], project.wt_root(p["name"]))
    Path(integ, "calc.py").write_text("def mul(a, b):\n    return a * b\n", encoding="utf-8")
    git(integ, "add", "calc.py")
    git(integ, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "jc: принято t1")
    accept_with_gates(con, p, "t1")
    control.tick("demo", leaders, Navigator(AGREE, AGREE), con=con)
    text = c.read_text(encoding="utf-8")
    assert props(c)["status"] == "Готово" and props(c)["done"] == "true" and props(c)["jc_commit"]
    for part in ("**Статус:** цель достигнута.", "mul и тест на отрицательные готовы", "приняты 1 из 1: t1",
                 "jc: принято t1", "`calc.py`", "пройдены: 1 из 1", "второе мнение «принять» — 1",
                 "**Готово к независимому аудиту:** да", "jarvis-code accept demo", "нужны ли отрицательные?"):
        assert part in text, part
    led = orders.load_ledger()["orders"]
    assert [e["state"] for e in led.values()] == ["done"] and list(led.values())[0]["audit_ready"] is True


def test_an_unreached_order_waits_for_the_owner_and_is_never_requeued(loop):
    con, p, vault, _ = loop
    c = card(vault, "Умножение")
    leaders = Leaders(review={"done": False, "summary": "mul не вышла: тесты падают", "actions": []})
    control.tick("demo", leaders, Navigator(AGREE), con=con)
    con.execute("update task set state='needs_owner', why='исполнители не справились' where key='t1'")
    control.tick("demo", leaders, Navigator(AGREE, AGREE), con=con)
    text = c.read_text(encoding="utf-8")
    assert props(c)["status"] == "Ждёт владельца" and "done" not in props(c)
    assert "цель не достигнута" in text and "t1 — needs_owner (исполнители не справились)" in text
    assert "**Готово к независимому аудиту:** нет — цель не достигнута." in text
    assert not [n for n in backlog() if n.startswith(orders.PREFIX)]                     # not back into the queue
    c.write_text(text.replace("status: Ждёт владельца", "status: Новое"), encoding="utf-8", newline="\n")
    control.tick("demo", leaders, Navigator(AGREE), con=con)
    assert props(c)["status"] == "Ждёт владельца" and "второй раз не выполняю" in c.read_text(encoding="utf-8")


def test_a_broken_board_never_stops_the_loop(loop, monkeypatch):
    con, _, vault, _ = loop
    card(vault, "Умножение")

    def broken(*a, **k):
        raise OSError("диск недоступен")
    monkeypatch.setattr(orders, "intake", broken)
    assert control.tick("demo", Leaders(), Navigator(AGREE), con=con) == "waiting"      # the backlog goal goes on
    st = control.load("demo")
    assert st["goal"]["id"] == "001-mul.md" and any("поручения с доски (приём)" in e for e in st["errors"])
