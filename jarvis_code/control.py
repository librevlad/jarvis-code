"""JARVIS Control Loop — the controlling layer over JARVIS Code (owner, 30.11.2026).

A finite-state machine in plain Python. Models make the intellectual decisions; the program owns the life cycle,
the budgets and the acceptance criteria (the gates of the orchestrator stay as they are).

    idle ─► study ─► consult ─► planning ─► executing ─► review ─┬─► done ─► idle
                       ▲                        ▲               ├─► planning   (follow-up requests)
                       └──── (deadlock) ────────┴───────────────┴─► executing  (retries)

- idle: the next goal from <profile>/backlog/<project>/*.md (the autopilot leaves the backlog to this loop).
- study: the leader — the most capable model that answers now — reads the goal, the project, JARVIS memory and the
  handoff state, and writes a plan in words with constraints and questions for the navigator.
- consult: a dialogue with the navigator (the owner's text ChatGPT, navigator.py) until it agrees or the round limit;
  what stays unresolved is written down. No navigator — the leader decides alone and the question stays open.
- planning: the existing Planner turns the agreed plan into small tasks with acceptance tests (its own checks).
- executing: the existing orchestrator works the tasks (the autopilot runs it); the loop only waits, spending nothing.
- review: the leader reads the gate results and decides: the goal is reached, a retry with another brain, a follow-up
  request, a new ranking of leaders, lessons. Lessons about checks and rules become requests in the self-development
  backlog (every error improves the rules or the checks); memory lessons go into the handoff note.

Handoff: the whole state — goal, plan, progress, decisions, constraints, errors, open questions, next step — is saved
after every step to <profile>/control/<project>.json and rendered as a note in JARVIS memory. A leader that runs out of
quota is put on cooldown and the next one continues from that state; every step starts from the top of the ranking,
so a stronger model that is back takes over at the next step. Nobody answers — the state is kept and the next tick
(the scheduler, every 10 minutes) tries again.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import time
import urllib.request

from . import conf, context, db, gitops, navigator, orchestrator, orders, planner, project, review

DEFAULT_LEADERS = ["codex", "opencode/big-pickle", "swarm/smart", "opencode/deepseek-v4.1-flash-free"]
LIMITS = {"consult_rounds": 3, "reviews": 6, "retries_per_task": 1, "followups": 3, "plan_failures": 2,
          "leader_timeout": 900, "cooldown": 1800, "bad_answer_cooldown": 600, "navigator_cooldown": 1800,
          "tick_seconds": 2700, "navigator_timeout": 900}
OPEN = ("ready", "rework", "running", "verifying", "waiting_quota")
KEEP = 15                                              # entries of each list shown in the note and to the leader
LEADER_MD = os.path.join(os.path.dirname(os.path.abspath(__file__)), "leader.md")


# ---- the persistent state ---------------------------------------------------------------------------------------
def fresh() -> dict:
    return {"goal": None, "phase": "idle", "plan": "", "constraints": [], "progress": [], "decisions": [],
            "errors": [], "open_questions": [], "disagreements": [], "lessons": [], "next_step": "",
            "tasks": [], "pending": [], "consult": None, "dialog": [], "counters": {}, "retried": {},
            "leader": "", "leaders": list(DEFAULT_LEADERS), "cooldown": {}, "navigator": {"thread": "", "until": 0},
            "known_models": [], "new_models": [], "goals_done": [], "waiting": ""}


def state_path(name: str) -> str:
    return os.path.join(conf.PROFILE, "control", f"{name}.json")


def load(name: str) -> dict:
    st = fresh()
    try:
        with open(state_path(name), encoding="utf-8") as f:
            st.update(json.load(f))
    except (OSError, ValueError):
        pass
    return st


UNAVAILABLE = "Цикл: состояние недоступно"            # the status line when the state cannot be read
_SPACES = re.compile(r"\s+")


def _inline(text: str, limit: int | None = None) -> str:
    """One line for the status: a run of whitespace becomes one space, the edges are trimmed, the length is
    limited to the first characters without an ellipsis."""
    out = _SPACES.sub(" ", text).strip()
    return out if limit is None else out[:limit]


def status_line(name: str) -> str:
    """One line about the control loop for `status` (CLI and MCP), read from <profile>/control/<name>.json as it
    is. No state file — an empty line (nothing to show); an unreadable, broken or wrongly shaped one — «состояние
    недоступно», never a fresh idle invented over an error. It does not create the folder, does not write the
    state and does not ask the models or tick the loop."""
    try:
        with open(state_path(name), encoding="utf-8") as f:
            st = json.load(f)
    except FileNotFoundError:
        return ""
    except Exception:                                          # noqa: BLE001 — a status line never raises
        return UNAVAILABLE
    if not isinstance(st, dict):
        return UNAVAILABLE
    phase, goal = st.get("phase"), st.get("goal")
    if not isinstance(phase, str) or not _inline(phase):
        return UNAVAILABLE
    if goal is None:
        aim = "нет"
    elif (isinstance(goal, dict) and isinstance(goal.get("id"), str) and isinstance(goal.get("text"), str)
          and _inline(goal["id"]) and _inline(goal["text"])):
        aim = f"{_inline(goal['id'])} — {_inline(goal['text'], 80)}"
    else:
        return UNAVAILABLE
    leader, waiting = st.get("leader", ""), st.get("waiting", "")
    if not (isinstance(leader, str) and isinstance(waiting, str)):
        return UNAVAILABLE
    line = f"Цикл: {_inline(phase)}; цель: {aim}; руководитель: {_inline(leader) or 'не выбран'}"
    if _inline(waiting):
        line += f"; ждёт: {_inline(waiting)}"
    return line


def note_path(name: str, cfg: dict) -> str:
    folder = cfg.get("memory") or "Проекты/local-ai"
    return os.path.join(context.VAULT, *folder.split("/"), f"Управление JARVIS Code — {name}.md")


def save(name: str, st: dict, cfg: dict | None = None) -> None:
    os.makedirs(os.path.dirname(state_path(name)), exist_ok=True)
    tmp = state_path(name) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=1)
    os.replace(tmp, state_path(name))
    if cfg is not None and cfg.get("control_note", True):
        path = note_path(name, cfg)
        if os.path.isdir(os.path.dirname(path)):
            with open(path, "w", encoding="utf-8", newline="\n") as f:
                f.write(handoff(st, name, note=True))


def stamp() -> str:
    return conf.now()[:16].replace("T", " ")


def note(st: dict, key: str, text: str) -> None:
    st[key].append(f"{stamp()} — {text}"[:1500])
    del st[key][:-60]


def handoff(st: dict, name: str, note: bool = False) -> str:
    """The state a new leader continues from — and the note in JARVIS memory the owner reads."""
    g = st.get("goal") or {}
    lines = [f"# Управление JARVIS Code — {name}", ""] if note else ["# Состояние работы (передача управления)", ""]
    if note:
        lines += ["Пишет управляющий цикл (jarvis_code/control.py) после каждого шага. Правки здесь цикл не читает.", ""]
    lines += [f"Фаза: {st['phase']}" + (f" — ждёт: {st['waiting']}" if st.get("waiting") else ""),
              f"Руководитель: {st.get('leader') or 'ещё не выбран'}; порядок: {', '.join(st['leaders'])}", ""]
    lines += ["## Цель", (g.get("text") or "нет").strip(), ""]
    lines += ["## План", (st.get("plan") or "ещё нет").strip(), ""]
    for title, key in (("Ограничения", "constraints"), ("Прогресс", "progress"), ("Решения", "decisions"),
                       ("Ошибки", "errors"), ("Открытые вопросы", "open_questions"),
                       ("Разногласия со штурманом", "disagreements"), ("Уроки", "lessons")):
        items = st.get(key) or []
        lines += [f"## {title}"] + ([f"- {x}" for x in items[-KEEP:]] or ["- нет"]) + [""]
    if st.get("tasks"):
        lines += ["## Задачи цели", ", ".join(st["tasks"]), ""]
    if st.get("new_models"):
        lines += ["## Появились модели", ", ".join(st["new_models"]), ""]
    lines += ["## Следующий шаг", st.get("next_step") or "по фазе", ""]
    return "\n".join(lines)


# ---- leaders ----------------------------------------------------------------------------------------------------
def system_prompt() -> str:
    try:
        with open(LEADER_MD, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return "Ты — руководитель разработки JARVIS Code. Отвечай одним блоком ```json."


def lead(st: dict, prompt: str, wt: str, asker, e, now: float) -> dict | None:
    """The most capable leader that answers now. A failure puts the model on cooldown and the next one answers from
    the same state; every call starts from the top, so a stronger model that is back takes over."""
    system = system_prompt()
    for m in st["leaders"]:
        if float(st["cooldown"].get(m, 0)) > now:
            continue
        try:
            text = asker(m, prompt, wt, LIMITS["leader_timeout"], e, system)
        except Exception as ex:                             # quota, network, timeout: the next leader
            st["cooldown"][m] = now + LIMITS["cooldown"]
            note(st, "errors", f"руководитель {m} недоступен: {str(ex)[:200]}")
            continue
        data, err = planner.extract_json(text)
        if data is None:
            try:
                text = asker(m, prompt + "\n\nОтвет не разобрался: " + err + ". Пришли ТОЛЬКО один блок ```json.",
                             wt, LIMITS["leader_timeout"], e, system)
                data, err = planner.extract_json(text)
            except Exception:                               # noqa: BLE001
                data = None
        if data is None:
            st["cooldown"][m] = now + LIMITS["bad_answer_cooldown"]
            note(st, "errors", f"руководитель {m} ответил не по формату: {err}")
            continue
        if st.get("leader") != m:
            note(st, "decisions", f"руководство: {st.get('leader') or 'начало'} → {m}")
            st["leader"] = m
        st["waiting"] = ""
        return data
    st["waiting"] = "ни один руководитель сейчас не отвечает — продолжу, когда вернутся квоты"
    return None


def discover_models() -> list:
    """Models the swarm router offers now (local ones on the laptop among them)."""
    try:
        with open(conf.SWARM_KEY, encoding="utf-8") as f:
            key = f.readline().strip()
    except OSError:
        key = ""
    req = urllib.request.Request("http://127.0.0.1:18200/v1/models", headers={"Authorization": f"Bearer {key}"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            data = json.loads(r.read().decode("utf-8"))
    except Exception:                                       # noqa: BLE001
        return []
    return sorted({"swarm/" + str(m.get("id")) for m in data.get("data") or [] if m.get("id")})


# ---- the steps --------------------------------------------------------------------------------------------------
STUDY = """# Шаг: изучение цели
Изучи цель, состояние работы, проект и память JARVIS ниже. Составь план словами: шаги, порядок, что проверить, где
риски. Ответь одним блоком ```json:
{"analysis": "что понял о цели и проекте, 3–8 предложений",
 "plan": "план по шагам; каждый шаг — проверяемый результат",
 "constraints": ["что нельзя нарушать"],
 "questions": ["спорное, что стоит обсудить со штурманом"],
 "to_navigator": "сообщение штурману: цель, ключевые факты, твой план и вопросы — коротко и по существу",
 "next_step": "что дальше"}"""

REVISE = """# Шаг: ответ штурману
Штурман ответил (ниже). Разбери каждое замечание по существу: верное — прими и исправь план, неверное — объясни
почему. Ответь одним блоком ```json:
{"plan": "план с учётом принятого",
 "accepted": ["принятые замечания"],
 "rejected": [{"point": "отклонённое замечание", "why": "почему"}],
 "actions": [], "done": false,
 "to_navigator": "ответ штурману: что принял, что нет и почему; спроси, согласен ли он теперь"}
"actions" и "done" — только если обсуждали разбор результатов (формат — как в шаге разбора)."""

REVIEW = """# Шаг: разбор результатов
Задачи цели закончили работу (факты ниже: состояния, отказы проверок, отзывы второго мнения). Реши, что дальше.
Ответь одним блоком ```json:
{"done": false,
 "summary": "что достигнуто и чего нет",
 "actions": [{"type": "retry", "task": "ключ", "brain": ["модель"]},
             {"type": "followup", "request": "новая просьба планировщику: что сделать, как проверить"},
             {"type": "rank", "leaders": ["модели-руководители от сильной к слабой"]}],
 "lessons": [{"kind": "check|rule|memory", "text": "урок: что повторяется и как это предотвратить"}],
 "to_navigator": "если нужен совет штурмана (тупик, спорное решение) — сообщение ему; иначе пусто",
 "next_step": "что дальше"}
done=true — только если цель достигнута: все её задачи приняты проверками или оставшиеся не нужны для цели."""


def _facts_tasks(con, prow, keys: list) -> str:
    out = []
    rows = {r["key"]: r for r in db.tasks(con, prow["id"])}
    for k in keys:
        r = rows.get(k)
        if not r:
            continue
        line = f"- {k}: {r['state']}" + (f" — {r['why'][:300]}" if r["why"] else "")
        if r["state"] not in ("accepted", "cancelled"):
            fin = db.finished_attempts(con, r["id"])
            if fin and fin[-1]["feedback"]:
                line += f"\n  последний отказ ({fin[-1]['model']}): {fin[-1]['feedback'][:1200]}"
        out.append(line)
    return "\n".join(out) or "- задач нет"


def _facts_models(st: dict, now: float) -> str:
    cd = {m: int((t - now) / 60) for m, t in st["cooldown"].items() if float(t) > now}
    lines = [f"Руководители: {', '.join(st['leaders'])}; отдыхают (мин): {cd or 'никто'}"]
    if st.get("new_models"):
        lines.append(f"Появились модели (проверить, не сильнее ли нынешнего руководителя): {', '.join(st['new_models'])}")
    return "\n".join(lines)


def _consult(st: dict, message: str, wt: str, asker, e, nav, now: float, topic: str) -> dict:
    """A dialogue with the navigator until agreement or the round limit; returns the leader's last revision."""
    last = {}
    if float(st["navigator"].get("until", 0)) > now:
        note(st, "decisions", f"{topic}: решено без штурмана (он недоступен)")
        note(st, "open_questions", f"сверить со штурманом: {topic}")
        return last
    repo = navigator.repo_line(navigator.public_repo(wt))   # a public repository: a link instead of pasted code
    for rnd in range(1, LIMITS["consult_rounds"] + 1):
        text = (repo if rnd == 1 else "") + message + navigator.FORMAT_REMINDER
        if not st["navigator"].get("thread"):
            text = navigator.BRIEF + "\n\n" + text
        try:
            ans = nav(text, st["navigator"].get("thread", ""), LIMITS["navigator_timeout"])
        except Exception as ex:                             # navigator.Unavailable and anything else on the page
            st["navigator"]["until"] = now + LIMITS["navigator_cooldown"]
            note(st, "decisions", f"{topic}: решено без штурмана — {str(ex)[:200]}")
            note(st, "open_questions", f"сверить со штурманом: {topic}")
            return last
        st["navigator"]["thread"] = ans.get("thread") or st["navigator"].get("thread", "")
        st["dialog"] = (st["dialog"] + [{"topic": topic, "round": rnd, "to": message[:2000],
                                         "answer": ans["text"][:4000]}])[-12:]
        if navigator.verdict(ans["text"]) == "agree":
            note(st, "decisions", f"{topic}: согласовано со штурманом (раунд {rnd})")
            return last
        rev = lead(st, REVISE + "\n\n# Ответ штурмана\n" + ans["text"][:8000] + "\n\n" + handoff(st, ""), wt,
                   asker, e, now)
        if rev is None:
            note(st, "open_questions", f"{topic}: разговор со штурманом прерван — нет руководителя")
            return last
        last = rev
        if rev.get("plan"):
            st["plan"] = str(rev["plan"])
        for p in rev.get("rejected") or []:
            if isinstance(p, dict) and rnd == LIMITS["consult_rounds"]:
                note(st, "disagreements", f"{topic}: {p.get('point', '')} — руководитель: {p.get('why', '')}")
        message = str(rev.get("to_navigator") or "Учёл замечания (план выше). Согласен ли ты теперь?")
    note(st, "decisions", f"{topic}: за {LIMITS['consult_rounds']} раунда согласия нет — разногласия записаны")
    return last


def _busy(name: str) -> bool:
    from . import autopilot                                # the same lock rule as the autopilot, network slots too
    return bool(autopilot.busy_any(name))


def _kaizen(st: dict, cfg: dict, lesson: dict) -> str:
    """A check or rule lesson becomes a request in the self-development backlog."""
    from . import autopilot
    target = cfg.get("kaizen_project") or "jc-self"
    d = autopilot.backlog_dir(target)
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, f"kaizen-{dt.datetime.now().strftime('%Y%m%d-%H%M%S')}-{len(os.listdir(d))}.md")
    kind = "автоматическую проверку" if lesson.get("kind") == "check" else "правило регламента (промпты, packet, RULES)"
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(f"Урок управляющего цикла ({stamp()}, цель: {(st.get('goal') or {}).get('text', '')[:200]}).\n\n"
                f"{lesson.get('text', '').strip()}\n\nСделать из этого {kind}, чтобы ошибка не повторялась; "
                "приёмочный тест воспроизводит случай. Архитектуру не менять, новых модулей без нужды не заводить.\n")
    return path


def _orders(what: str, st: dict, action):
    """The board of orders (orders.py) must never stop the loop: a failure is an error in the state, not a crash."""
    try:
        return action()
    except Exception as ex:                                 # noqa: BLE001
        note(st, "errors", f"поручения с доски ({what}): {type(ex).__name__}: {str(ex)[:200]}")
        return None


def intake_orders(name: str, st: dict) -> None:
    """New cards on the board of orders become goals of the projects the autopilot drives (orders.py)."""
    from . import autopilot
    projects = list((autopilot.config().get("projects") or {}).keys()) or [name]
    current = {name: (st.get("goal") or {}).get("id", "")}
    for line in (_orders("приём", st, lambda: orders.intake(projects, current)) or []) + \
            (_orders("итог", st, orders.flush) or []):
        note(st, "progress", f"поручения: {line}")


def step(name: str, st: dict, con, prow, cfg: dict, asker, nav, e, now: float) -> str:
    """One transition. Returns "continue" (take the next step now) or a reason to stop this tick."""
    phase = st["phase"]
    if phase == "idle":
        from . import autopilot
        req = autopilot.next_request(name)
        if not req:
            return "idle"
        with open(req, encoding="utf-8") as f:
            text = f.read().strip()
        autopilot._move(req, "done")
        st.update(goal={"id": os.path.basename(req), "text": text, "started": stamp()}, phase="study", plan="",
                  constraints=[], tasks=[], pending=[], counters={}, retried={}, consult=None, next_step="")
        note(st, "progress", f"новая цель {os.path.basename(req)}")
        _orders("начало", st, lambda: orders.started(name, st["goal"], prow))
        return "continue"

    if phase == "study":
        ctx = context.build(con, prow, st["goal"]["text"], cfg, prow["path"], budget=40_000)
        data = lead(st, STUDY + "\n\n" + handoff(st, name) + "\n\n" + ctx, prow["path"], asker, e, now)
        if data is None:
            return "no_leader"
        st["plan"] = str(data.get("plan") or "")
        st["constraints"] = [str(c) for c in data.get("constraints") or []][:20]
        st["open_questions"] = [f"{stamp()} — {q}" for q in data.get("questions") or []][:10]
        st["next_step"] = str(data.get("next_step") or "")
        st["consult"] = {"topic": "план", "message": str(data.get("to_navigator") or data.get("plan") or "")}
        note(st, "progress", "цель изучена, план составлен")
        st["phase"] = "consult"
        return "continue"

    if phase == "consult":
        c = st.get("consult") or {"topic": "план", "message": st["plan"]}
        rev = _consult(st, c["message"], prow["path"], asker, e, nav, now, c["topic"])
        st["consult"] = None
        if c["topic"] == "план":
            st["pending"] = [planning_request(st)]
            st["phase"] = "planning"
        else:
            st["phase"] = "review_apply"
            st["review"] = rev or st.get("review") or {}
        return "continue"

    if phase == "planning":
        if _busy(name):
            st["waiting"] = "идёт работа по задачам — планирую после неё"
            return "busy"
        while st["pending"]:
            req = st["pending"][0]
            try:
                draft = planner.make(con, prow, req, cfg, log=lambda *_: None)
                planner.approve(con, prow, draft["id"])
            except (planner.PlanError, ValueError, gitops.GitError, orchestrator.Locked) as ex:
                st["counters"]["plan_failures"] = st["counters"].get("plan_failures", 0) + 1
                note(st, "errors", f"план не составлен: {str(ex)[:300]}")
                if st["counters"]["plan_failures"] >= LIMITS["plan_failures"]:
                    st["pending"].pop(0)
                    st["phase"] = "review"
                    return "continue"
                return "plan_failed"
            keys = [t["key"] for t in draft["plan"]["tasks"]]
            st["tasks"] += keys
            st["pending"].pop(0)
            note(st, "progress", f"план {draft['id']} ({draft['planner']}): задачи {', '.join(keys)}")
        st["phase"] = "executing"
        st["waiting"] = ""
        return "continue"

    if phase == "executing":
        states = {r["key"]: r["state"] for r in db.tasks(con, prow["id"]) if r["key"] in st["tasks"]}
        if any(s in OPEN for s in states.values()):
            st["waiting"] = "исполнители работают над задачами цели"
            return "waiting"
        st["waiting"] = ""
        st["phase"] = "review"
        return "continue"

    if phase == "review":
        reviews = st["counters"].get("reviews", 0) + 1
        st["counters"]["reviews"] = reviews
        facts = (f"# Задачи цели\n{_facts_tasks(con, prow, st['tasks'])}\n\n# Модели\n{_facts_models(st, now)}\n\n"
                 f"Разбор {reviews} из {LIMITS['reviews']}; повторов задач осталось по {LIMITS['retries_per_task']} на "
                 f"задачу, новых просьб — {LIMITS['followups'] - st['counters'].get('followups', 0)}.")
        data = lead(st, REVIEW + "\n\n" + facts + "\n\n" + handoff(st, name), prow["path"], asker, e, now)
        if data is None:
            st["counters"]["reviews"] = reviews - 1
            return "no_leader"
        st["review"] = data
        st["next_step"] = str(data.get("next_step") or "")
        if str(data.get("to_navigator") or "").strip() and reviews < LIMITS["reviews"]:
            st["consult"] = {"topic": "разбор", "message": str(data["to_navigator"])}
            st["phase"] = "consult"
            return "continue"
        st["phase"] = "review_apply"
        return "continue"

    if phase == "review_apply":
        return apply_review(name, st, con, prow, cfg)

    if phase == "done":
        g = st["goal"] or {}
        _orders("итог", st, lambda: orders.finished(name, st, con, prow, cfg))   # an order: the result into its card
        st["goals_done"] = (st["goals_done"] + [{"id": g.get("id"), "finished": stamp(),
                                                 "summary": (st.get("review") or {}).get("summary", "")[:500]}])[-50:]
        note(st, "progress", f"цель {g.get('id')} закрыта")
        st.update(goal=None, phase="idle", tasks=[], pending=[], review={}, next_step="")
        return "continue"
    st["phase"] = "idle"
    return "continue"


def planning_request(st: dict) -> str:
    g = st["goal"]["text"]
    cons = "\n".join(f"- {c}" for c in st["constraints"]) or "- нет"
    return f"{g}\n\n## Согласованный план (руководитель и штурман)\n{st['plan']}\n\n## Ограничения\n{cons}"


def apply_review(name: str, st: dict, con, prow, cfg: dict) -> str:
    """The program applies the leader's decision within the budgets; it never touches the gates."""
    data = st.get("review") or {}
    for lesson in data.get("lessons") or []:
        if not isinstance(lesson, dict) or not str(lesson.get("text") or "").strip():
            continue
        if lesson.get("kind") in ("check", "rule"):
            path = _kaizen(st, cfg, lesson)
            note(st, "lessons", f"{lesson['text'][:300]} → просьба {os.path.basename(path)}")
        else:
            note(st, "lessons", lesson["text"][:500])
    retried, followups = False, False
    known = {r["key"]: r for r in db.tasks(con, prow["id"])}
    for a in data.get("actions") or []:
        if not isinstance(a, dict):
            continue
        if a.get("type") == "retry" and a.get("task") in known and a["task"] in st["tasks"]:
            k = a["task"]
            if st["retried"].get(k, 0) >= LIMITS["retries_per_task"] or known[k]["state"] in ("accepted", "cancelled"):
                note(st, "decisions", f"повтор {k} не дан: предел или задача уже закрыта")
                continue
            if a.get("brain"):
                project.set_brain(con, prow, [k], [str(m) for m in a["brain"]][:4])
            orchestrator.retry(con, name, k, 2)
            st["retried"][k] = st["retried"].get(k, 0) + 1
            note(st, "decisions", f"повтор {k}" + (f" с мозгом {', '.join(a['brain'])}" if a.get("brain") else ""))
            retried = True
        elif a.get("type") == "followup" and str(a.get("request") or "").strip():
            if st["counters"].get("followups", 0) >= LIMITS["followups"]:
                note(st, "decisions", "новая просьба не принята: предел новых просьб цели")
                continue
            st["counters"]["followups"] = st["counters"].get("followups", 0) + 1
            st["pending"].append(f"{st['goal']['text'][:1500]}\n\n## Что доделать\n{a['request']}")
            note(st, "decisions", f"новая просьба: {str(a['request'])[:200]}")
            followups = True
        elif a.get("type") == "rank" and isinstance(a.get("leaders"), list):
            ranked = [str(m) for m in a["leaders"] if isinstance(m, str) and m.strip()][:10]
            if ranked:
                st["leaders"] = list(dict.fromkeys(ranked + DEFAULT_LEADERS))
                note(st, "decisions", f"новый порядок руководителей: {', '.join(st['leaders'])}")
    if data.get("done"):
        note(st, "progress", f"цель достигнута: {str(data.get('summary') or '')[:300]}")
        st["phase"] = "done"
    elif followups:
        st["phase"] = "planning"
    elif retried:
        st["phase"] = "executing"
    else:
        note(st, "open_questions", f"цель {st['goal']['id']} закрыта недостигнутой: {str(data.get('summary') or '')[:300]}")
        st["phase"] = "done"
    if st["counters"].get("reviews", 0) >= LIMITS["reviews"] and st["phase"] != "done":
        note(st, "open_questions", f"цель {st['goal']['id']}: предел разборов — закрыта, нужен взгляд владельца")
        st["phase"] = "done"
    return "continue"


def tick(name: str, asker=None, nav=None, now_fn=time.time, con=None) -> str:
    """Steps until there is nothing to do now; the state is saved after every step."""
    own = con is None
    con = con or db.connect()
    try:
        prow = db.project(con, name)
        if not prow:
            raise ValueError(f"нет проекта {name}")
        cfg = conf.load_project_config(prow["path"], prow["name"])
        fresh_state = not os.path.exists(state_path(name))
        st = load(name)
        if fresh_state and cfg.get("leaders"):           # the project's first ranking; later the leader owns it
            st["leaders"] = list(dict.fromkeys([str(m) for m in cfg["leaders"]] + DEFAULT_LEADERS))
        asker = asker or planner.ask
        nav = nav or (lambda text, thread, timeout: navigator.ask(text, thread, timeout))
        e = None
        if asker is planner.ask:
            from . import runner
            e = runner.env()
        found = discover_models() if asker is planner.ask else []
        if found:
            new = [m for m in found if m not in st["known_models"]]
            if st["known_models"] and new:
                st["new_models"] = (st["new_models"] + new)[-20:]
                note(st, "progress", f"появились модели: {', '.join(new)}")
            st["known_models"] = found
        intake_orders(name, st)                         # orders from the board: before the idle step takes a goal
        save(name, st, cfg)
        start, why = now_fn(), "continue"
        while why == "continue" and now_fn() - start < LIMITS["tick_seconds"]:
            why = step(name, st, con, prow, cfg, asker, nav, e, now_fn())
            save(name, st, cfg)
        return why
    finally:
        if own:
            con.close()


def adopt(name: str, goal: str, keys: list) -> dict:
    """Take tasks that already exist (planned before the loop) as the current goal, in the executing phase."""
    con = db.connect()
    try:
        prow = db.project(con, name)
        cfg = conf.load_project_config(prow["path"], prow["name"])
        st = load(name)
        st.update(goal={"id": "adopted", "text": goal, "started": stamp()}, phase="executing", tasks=list(keys),
                  pending=[], counters={}, retried={})
        note(st, "progress", f"принята текущая очередь: {len(keys)} задач")
        save(name, st, cfg)
        return st
    finally:
        con.close()
