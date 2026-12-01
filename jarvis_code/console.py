"""JARVIS Code for ChatGPT and the JARVIS panel (owner, 1.12.2026: «Обеспечь доступ ChatGPT через JARVIS MCP к
актуальному состоянию задач, моделей, воркеров и управляющего цикла, а также возможность менять приоритеты,
приостанавливать и возобновлять работу в пределах проекта JARVIS Code. Не расширяй доступ к остальной системе»;
«я хочу видеть админку jarvis code в панели jarvis»).

Two notes in the owner's JARVIS memory, in the folder of autopilot.json "console" (for the owner —
"Проекты/JARVIS Code"). ChatGPT reaches them through the JARVIS memory server (memory_read, memory_write), the panel
and the phone through the vault sync:
- «Состояние JARVIS Code.md» — written by the autopilot: the time, the control loop, the runs and slots, every task
  (state, last executor and outcome), the models (what answered and what hit a limit in the last two hours), the
  workers. Rewritten when something changed, and at least once an hour, so its time shows the system is alive.
- «Пульт JARVIS Code.md» — read on every tick: lines `pause: да|нет` (every project of JARVIS Code stops after its
  current attempt, or goes on), `slots: N` (tasks done at once on this computer, 1–6), `first: [keys]` (tasks to
  take first, in this order). Plain lines of the text, not properties of the header: memory_write keeps a note's
  header when ChatGPT rewrites it, and appending a line is allowed to it everywhere — the last line with a key wins.
  `pause` and `first` are applied when they change, so `jarvis-code pause` from the command line is not undone by
  the note. Nothing else can be changed from there.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re

from . import conf, context, db

STATE_NOTE = "Состояние JARVIS Code.md"
CONTROL_NOTE = "Пульт JARVIS Code.md"
MAX_SLOTS = 6
CONTROL_TEMPLATE = """# Пульт JARVIS Code

pause: нет
slots: 3
first: []

Меняйте строки выше: владелец — в Obsidian или в панели JARVIS, ChatGPT — через `memory_write` (переписать
заметку или просто дописать в конец строку, например `pause: да`: действует последняя строка с ключом). JARVIS Code
читает их при каждом заходе автопилота (раз в 10 минут, пока ноутбук включён).

- `pause` — `да`: все проекты JARVIS Code останавливаются после текущей попытки; `нет`: работа продолжается.
- `slots` — сколько задач делается одновременно на этом ноутбуке, от 1 до 6.
- `first` — ключи задач, которые брать первыми, по порядку, например `[split_parent_frame, mode_planning]`.
  Ключи и состояние задач — в заметке «Состояние JARVIS Code».

Больше отсюда ничего не меняется: приёмка, бюджеты и код — у JARVIS Code.
"""


def folder() -> str:
    try:
        with open(os.path.join(conf.PROFILE, "autopilot.json"), encoding="utf-8") as f:
            name = json.load(f).get("console") or ""
    except (OSError, ValueError):
        return ""
    if not name or not os.path.isdir(context.VAULT):
        return ""
    return os.path.join(context.VAULT, *name.split("/"))


def _yes(value) -> bool:
    return str(value).strip().lower() in ("да", "yes", "true", "1", "on")


def read_control(path: str) -> dict:
    if not os.path.exists(path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write(CONTROL_TEMPLATE)
    with open(path, encoding="utf-8") as f:
        text = f.read().replace("\r\n", "\n")
    props = {}
    for m in re.finditer(r"^[ \t]*(pause|slots|first)[ \t]*:[ \t]*(.*?)[ \t]*$", text, re.M):
        props[m.group(1)] = m.group(2)                       # the last line with a key wins: appending works
    first = [k.strip().strip("`'\"") for k in str(props.get("first") or "").strip().strip("[]").split(",")]
    try:
        slots = max(1, min(MAX_SLOTS, int(str(props.get("slots") or 1).strip())))
    except ValueError:
        slots = 1
    return {"pause": _yes(props.get("pause")), "slots": slots, "first": [str(k).strip() for k in first if str(k).strip()]}


def _applied_path() -> str:
    return os.path.join(conf.PROFILE, "console-applied.json")


def apply(con, projects: dict, ctl: dict, log=print) -> list:
    """`pause` and `first` of the control note, when they changed since the last time they were applied."""
    try:
        with open(_applied_path(), encoding="utf-8") as f:
            last = json.load(f)
    except (OSError, ValueError):
        last = {}
    done = []
    rows = [r for r in con.execute("select * from project") if r["name"] in projects]
    if last.get("pause") != ctl["pause"]:
        for r in rows:
            con.execute("update project set paused=? where id=?", (int(ctl["pause"]), r["id"]))
        done.append("pause" if ctl["pause"] else "resume")
        log(f"пульт: {'пауза' if ctl['pause'] else 'работа продолжается'} — {', '.join(projects)}")
    if last.get("first") != ctl["first"]:
        for r in rows:
            con.execute("update task set prio=0 where project_id=?", (r["id"],))
            for i, key in enumerate(ctl["first"]):
                con.execute("update task set prio=? where project_id=? and key=?", (len(ctl["first"]) - i, r["id"], key))
        done.append("first")
        log(f"пульт: сначала {', '.join(ctl['first']) or 'обычный порядок'}")
    with open(_applied_path(), "w", encoding="utf-8") as f:
        json.dump({"pause": ctl["pause"], "first": ctl["first"]}, f, ensure_ascii=False)
    return done


def _alive_slots(name: str) -> list:
    from . import autopilot
    out = []
    if os.path.isdir(conf.LOCK_DIR):
        for fn in sorted(os.listdir(conf.LOCK_DIR)):
            if fn.endswith(".lock") and (fn == f"{name}.lock" or fn.startswith(name + "@")) and autopilot.busy(fn[:-5]):
                out.append(fn[:-5].partition("@")[2] or "основной")
    return out


def state_text(con, projects: dict, ctl: dict, now: dt.datetime) -> str:
    from . import control, network
    since = (now - dt.timedelta(hours=2)).isoformat(timespec="seconds")
    out = []
    for name in projects:
        prow = db.project(con, name)
        if not prow:
            continue
        st = control.load(name)
        goal = st.get("goal") or {}
        rows = db.tasks(con, prow["id"])
        by = {}
        for r in rows:
            by[r["state"]] = by.get(r["state"], 0) + 1
        out += [f"## Проект {name}", "",
                f"- Работа: {'на паузе' if prow['paused'] else 'идёт'}; потоки сейчас: "
                f"{', '.join(_alive_slots(name)) or 'нет'}; пульт: slots {ctl['slots']}.",
                f"- Управляющий цикл: фаза {st.get('phase') or '—'}, цель {goal.get('id') or '—'}, "
                f"руководитель {st.get('leader') or '—'}" + (f", ждёт: {st['waiting']}" if st.get("waiting") else "") + ".",
                "- Задачи: " + ", ".join(f"{k} {v}" for k, v in sorted(by.items())) + ".", "",
                "| Задача | Состояние | Попыток | Последняя попытка |", "| --- | --- | --- | --- |"]
        for r in sorted(rows, key=lambda r: (r["state"] in ("accepted", "cancelled"), -(r["prio"] or 0), r["id"])):
            att = db.attempts(con, r["id"])
            last = att[-1] if att else None
            lastx = f"{last['model']}: {last['outcome'] or 'идёт'} ({(last['started'] or '')[5:16]})" if last else "—"
            out.append(f"| {r['key']}{' ★' if r['prio'] else ''} | {r['state']} | {len(att)} | {lastx} |")
        out.append("")
        models = {}
        for a in con.execute("select a.model, a.outcome from attempt a join task t on t.id=a.task_id where "
                             "t.project_id=? and a.started>=?", (prow["id"], since)):
            m = models.setdefault(a["model"], {})
            m[a["outcome"] or "идёт"] = m.get(a["outcome"] or "идёт", 0) + 1
        out += ["Модели за последние два часа (исходы попыток):", ""]
        out += [f"- {m}: " + ", ".join(f"{k} {v}" for k, v in sorted(c.items())) for m, c in sorted(models.items())] \
            or ["- попыток не было"]
        out.append("")
    workers = network.status_lines()
    out += ["## Воркеры JARVIS Network", ""] + ([f"- {w}" for w in workers] or ["- нет"]) + [""]
    return "\n".join(out)


def write_state(con, projects: dict, ctl: dict, path: str, now: dt.datetime | None = None) -> bool:
    now = now or dt.datetime.now().astimezone()
    body = state_text(con, projects, ctl, now)
    digest = hashlib.sha1(body.encode("utf-8")).hexdigest()
    mark = os.path.join(conf.PROFILE, "console-state.json")
    try:
        with open(mark, encoding="utf-8") as f:
            seen = json.load(f)
    except (OSError, ValueError):
        seen = {}
    fresh = now.timestamp() - float(seen.get("at") or 0) < 3600
    if seen.get("digest") == digest and fresh and os.path.exists(path):
        return False
    stamp = now.isoformat(timespec="seconds")
    text = (f"---\nupdated: {stamp}\n---\n# Состояние JARVIS Code\n\nСнимок {stamp[:16].replace('T', ' ')}: пишет "
            "автопилот JARVIS Code, когда что-то меняется, и не реже раза в час — снимок старше часа значит, что "
            "ноутбук выключен или автопилот стоит. Управление — заметка «Пульт JARVIS Code».\n\n" + body)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    with open(mark, "w", encoding="utf-8") as f:
        json.dump({"digest": digest, "at": now.timestamp()}, f)
    return True


def tick(projects: dict, log=print, con=None) -> dict:
    """The control note applied, the state note written; returns the control (slots for the autopilot)."""
    base = folder()
    if not base:
        return {}
    own = con is None
    con = con or db.connect()
    try:
        ctl = read_control(os.path.join(base, CONTROL_NOTE))
        apply(con, projects, ctl, log)
        write_state(con, projects, ctl, os.path.join(base, STATE_NOTE))
        return ctl
    finally:
        if own:
            con.close()
