"""Leading a project (RFC §6–§9): the next ready task, an attempt in its own worktree, the gates, merge or rework.

Everything the program decides comes from facts it computed itself: the diff, the gate output, git history. The
executor's words go only into the attempt's report. A task gets `budget` attempts; the ladder moves along the
project's model list (same model with feedback, then the next model; the same failure twice — the next model at
once). After a crash `recover` closes cut attempts, removes their worktrees and continues; a merge that happened
just before the crash is found in the integration branch's history.
"""
from __future__ import annotations

import json
import os
import re
import sys

from . import conf, db, gates, gitops, packet, planner, procs, project, review, runner

DONE = ("accepted", "needs_owner", "waiting_quota", "cancelled")
NOT_BUDGET = ("interrupted", "quota")

_TSTAMP = re.compile(r"^\[\d{2}:\d{2}:\d{2}\] ")


def stamp_line(text):
    """[ЧЧ:ММ:СС] on every physical line of a journal message, once per line (already stamped lines stay put)."""
    if not isinstance(text, str):
        return text
    stamp = conf.now()[11:19]
    out = []
    for part in text.splitlines(keepends=True) or [""]:
        body = part.rstrip("\r\n")
        ending = part[len(body):]
        out.append((body if _TSTAMP.match(body) else f"[{stamp}] {body}") + ending)
    return "".join(out)


def stamped_log(log):
    """Give the user's callback one [HH:MM:SS] stamp per line, even through recover/attempt/split nested calls.

    The wrapper is marked so a second `run` (or a nested call that already got it) never stamps a line twice; the
    original callback still receives every message, once, with its type kept for non-strings.
    """
    if getattr(log, "_jc_stamped", False):
        return log

    def write(message):
        return log(stamp_line(message))

    write._jc_stamped = True
    return write


Locked = gitops.Locked


def lock(name: str, slot: str = "") -> str:
    """The run's lock: one per project, and one more per network slot ("<project>@<worker>.lock")."""
    os.makedirs(conf.LOCK_DIR, exist_ok=True)
    path = os.path.join(conf.LOCK_DIR, f"{name}@{slot}.lock" if slot else f"{name}.lock")
    for _ in range(3):
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode())
            os.close(fd)
            return path
        except FileExistsError:
            try:
                with open(path, encoding="utf-8") as f:
                    pid = int(f.read().strip() or 0)
            except (OSError, ValueError):
                pid = 0
            if pid and pid != os.getpid() and procs.pid_alive(pid):
                raise Locked(f"проект {name} уже ведёт процесс {pid}")
            try:
                os.remove(path)                 # the previous owner of the lock is dead
            except OSError:
                pass
    raise Locked(f"не удалось взять замок проекта {name}")


def unlock(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


def task_dict(row) -> dict:
    d = dict(row)
    for k in ("accept", "files", "depends"):
        d[k] = db.loads(d.get(k), []) or []
    d["limits"] = db.loads(d.get("limits"), {}) or {}
    d["models"] = conf.resolve_models(db.loads(d.get("models"), []) or [])
    d["parent_goal"] = str(d.get("parent_goal") or "")            # the common goal, word for word
    d["parent"] = str(d.get("parent") or "")
    return d


def effective(cfg: dict, task: dict) -> dict:
    """The project's settings with the task's own contract on top: its frame, its own brains (instead of the
    project's list, so the owner's choice is not silently replaced), and a critical task always gets a second
    opinion."""
    out = dict(cfg)
    out["limits"] = {**(cfg.get("limits") or {}), **(task.get("limits") or {})}
    out["models"] = task.get("models") or conf.resolve_models(cfg.get("models") or conf.DEFAULT_MODELS)
    if task.get("critical"):
        out["review"] = "required"
    return out


def _alive(pid) -> bool:
    return bool(pid) and (int(pid) == os.getpid() or procs.pid_alive(int(pid)))


def recover(con, prow, e: dict | None = None, log=print) -> list:
    """After a crash. Other runs of the project (network slots) may be alive: only attempts and tasks of dead
    processes are touched."""
    notes = []
    with gitops.integ_lock(prow["name"]):
        integ = gitops.ensure_integration(prow["path"], prow["base"], prow["integration"],
                                          project.wt_root(prow["name"]))
        merged = gitops.merged_keys(integ)
        synced = gitops.sync_with_base(integ, prow["base"])
    if synced:
        db.event(con, "synced", prow["id"], commit=synced, base=prow["base"])
        notes.append(f"ветка интеграции обновлена из {prow['base']}")
    for t in db.tasks(con, prow["id"]):
        for a in db.attempts(con, t["id"]):
            if a["finished"] or (_alive(a["pid"]) and a["pid"] != os.getpid()):
                continue
            if a["session"] and e:
                runner.interrupt(a["session"], e)
            gitops.remove_worktree(prow["path"], a["worktree"])
            con.execute("update attempt set finished=?, outcome='interrupted' where id=?", (conf.now(), a["id"]))
            db.event(con, "interrupted", prow["id"], t["id"], a["id"], n=a["n"])
            notes.append(f"{t['key']}: попытка {a['n']} прервана сбоем")
        t = db.task_row(con, t["id"])
        held = _alive(t["claim_pid"]) and t["claim_pid"] != os.getpid()        # another live slot works on it
        if t["key"] in merged and t["state"] != "accepted":
            db.set_state(con, t["id"], "accepted", "слияние было до сбоя — отметка восстановлена по истории git")
            notes.append(f"{t['key']}: принята (найдено слияние)")
        elif t["state"] in db.ACTIVE and not held:
            db.set_state(con, t["id"], "ready", "прервано сбоем, продолжаю")
        elif t["state"] == "waiting_quota":
            db.set_state(con, t["id"], "ready", "новый запуск: квоты могли вернуться")
    for n in notes:
        log("восстановление: " + n)
    return notes


def _overlap(a: list, b: list) -> bool:
    return any(gates.matches(x, b) or gates.matches(y, [x]) for x in a for y in b)


def next_task(con, prow, only: str | None = None):
    """The next task this run may take, claimed atomically: other runs of the project (JARVIS Network slots) do
    not get it. Independent only: its dependencies are accepted, and it shares no files with a task another live
    run holds."""
    rows = db.tasks(con, prow["id"])
    state = {r["key"]: r["state"] for r in rows}
    held_files = []
    for r in rows:
        if r["claim_pid"] and r["claim_pid"] != os.getpid() and _alive(r["claim_pid"]) and r["state"] not in DONE:
            held_files += db.loads(r["files"], []) or []
    for r in sorted(rows, key=lambda r: (-(r["prio"] or 0), r["id"])):      # the owner's `first`, then the plan
        if r["state"] not in ("ready", "rework"):
            continue
        if only and r["key"] != only:
            continue
        if r["claim_pid"] and r["claim_pid"] != os.getpid() and _alive(r["claim_pid"]):
            continue
        if not all(state.get(d) == "accepted" for d in db.loads(r["depends"], []) or []):
            continue
        if held_files and _overlap(db.loads(r["files"], []) or [], held_files):
            continue
        cur = con.execute("update task set claim_pid=?, updated=? where id=? and state in ('ready','rework') and "
                          "(claim_pid=0 or claim_pid=? or claim_pid=?)",
                          (os.getpid(), conf.now(), r["id"], r["claim_pid"], os.getpid()))
        if cur.rowcount == 1:
            return db.task_row(con, r["id"])
    return None


QUOTA_REST = 3600


def quota_resting(con, project_id: int, worker: str = "", now=None) -> set:
    """Models that answered "limit" (quota) in this project within QUOTA_REST, on this device: no task tries them
    until the rest is over (1.12.2026: every task tried both exhausted Zen models first — two empty attempts each)."""
    import datetime as dt
    now = now or dt.datetime.now().astimezone()
    since = (now - dt.timedelta(seconds=QUOTA_REST)).isoformat(timespec="seconds")
    return {r[0] for r in con.execute(
        "select distinct a.model from attempt a join task t on t.id=a.task_id where t.project_id=? and "
        "a.outcome='quota' and a.worker=? and a.finished>=?", (project_id, worker or "", since))}


def choose_model(models: list, hist: list, per_model: int = conf.DEFAULT_PER_MODEL) -> str | None:
    """The ladder (RFC §9) over the project's model list. A model spends at most `per_model` counted attempts on
    one task; a technical failure or the same failure twice moves on at once. None: every model has spent its
    share — the task needs a new plan or the owner."""
    spent = {}
    for h in hist:
        if h["outcome"] not in NOT_BUDGET:
            spent[h["model"]] = spent.get(h["model"], 0) + 1

    def fresh(m):
        return spent.get(m, 0) < per_model

    def after(m):
        i = models.index(m) if m in models else -1
        for k in range(1, len(models) + 1):
            cand = models[(i + k) % len(models)]
            if fresh(cand) and (cand != m or len(models) == 1):
                return cand
        return None

    if not hist:
        return models[0] if fresh(models[0]) else after(models[0])
    last = hist[-1]
    if last["outcome"] in ("executor_error", "quota"):
        return after(last["model"])
    if (len(hist) >= 2 and last["signature"] and hist[-2]["model"] == last["model"]
            and last["signature"] == hist[-2]["signature"]):
        return after(last["model"])                       # this model is stuck on the same failure
    return last["model"] if fresh(last["model"]) else after(last["model"])


def pending_tests(con, prow, current_key: str) -> list:
    """Acceptance tests of the project's other tasks that are not accepted yet, except this task's own ones.

    A test file may belong to several tasks: a cancelled parent still lists the test that the split moved to
    its last part, and two ready tasks may share one file. The current task must run its own acceptance test,
    otherwise the gate would silently ignore it and could accept broken work; the same file remains pending
    for the other tasks. Paths are compared after `gates.norm` (the separators differ) and keep a stable order
    without duplicates, so other tasks' unique files are never lost.
    """
    own = set()
    pending = []
    for r in db.tasks(con, prow["id"]):
        for a in db.loads(r["accept"], []) or []:
            path = gates.norm(a)
            if r["key"] == current_key:
                own.add(path)
            elif path not in pending:
                pending.append(path)
    return [p for p in pending if p not in own]


def prework_green(cfg: dict, accept: list, wt: str, e: dict | None = None) -> bool:
    """Whether the acceptance tests are fully green before the work starts (RFC П2).

    Runs the task's acceptance files through `gates.acceptance_outcomes` with the project's Python, the worktree
    as cwd, the given environment and the test timeout. True only on rc=0, no collection errors, test results for
    every accept file (paths compared after `gates.norm`) and `passed` for every result: a skipped, failed,
    errored or unknown outcome, an empty or partial report and a timeout (rc None) are not green. The tail text
    is never read: only the structured report counts. No explicit pytest interpreter or no accept files: False,
    and no tests run (a bare `pytest` or a non-pytest command is not ours to judge here).
    """
    python = gates.python_of(cfg)
    if not python or not accept:
        return False
    timeout = int((cfg.get("timeouts") or {}).get("test", 900))
    res = gates.acceptance_outcomes(python, list(accept), wt, timeout, env=e)
    if res.get("rc") != 0 or res.get("collection_errors"):
        return False
    seen = set()
    for t in res.get("tests") or []:
        if t.get("outcome") != "passed":
            return False
        if t.get("file"):
            seen.add(gates.norm(t["file"]))
    return all(gates.norm(f) in seen for f in accept)


def _finish(con, aid: int, outcome: str, signature: str = "", gates_info: dict | None = None, feedback: str = "",
            report: str = "", tokens: int = 0, secs: float = 0.0) -> None:
    con.execute("update attempt set finished=?, outcome=?, signature=?, gates=?, feedback=?, report=?, tokens=?, secs=? "
                "where id=?", (conf.now(), outcome, signature, json.dumps(gates_info or {}, ensure_ascii=False),
                               feedback, report[-3000:], tokens, secs, aid))


def _after_failure(con, prow, t, models: list, why: str) -> None:
    fin = db.finished_attempts(con, t["id"])
    used = [a for a in fin if a["outcome"] not in NOT_BUDGET]
    spent = {}
    for a in used:
        spent[a["model"]] = spent.get(a["model"], 0) + 1
    # the models that may still try this task: one that spent its share is out of the ladder, so "every model
    # answered quota" means every one of these (30.11: the swarm had spent its share, Big Pickle and DeepSeek kept
    # answering quota, and the task went round 300 times instead of waiting)
    live = [m for m in models if spent.get(m, 0) < t["per_model"]]
    recent = fin[-len(live):] if live else []
    exhausted = choose_model(models, [dict(a) for a in fin], t["per_model"]) is None
    if (live and len(recent) == len(live) and all(a["outcome"] == "quota" for a in recent)
            and {a["model"] for a in recent} >= set(live)):
        db.set_state(con, t["id"], "waiting_quota", "у всех моделей кончились квоты или они недоступны")
        db.event(con, "waiting_quota", prow["id"], t["id"])
    elif len(used) >= t["budget"] or exhausted:
        reason = f"после {len(used)} попыток" + (" (все модели исчерпали свою долю)" if exhausted else "")
        db.set_state(con, t["id"], "needs_owner", f"{reason}: {why}"[:400])
        db.event(con, "needs_owner", prow["id"], t["id"], why=why[:1000])
    else:
        db.set_state(con, t["id"], "rework", why[:400])


def attempt(con, prow, cfg: dict, t, executor=None, e: dict | None = None, log=print, reviewer=None,
            preparer=None) -> str:
    executor = executor or runner.execute
    task = task_dict(t)
    cfg = effective(cfg, task)
    device_models = getattr(executor, "models", None)     # a JARVIS Network worker runs only what it has
    if callable(device_models) and getattr(executor, "worker", ""):
        have = device_models()
        ours = [m for m in cfg["models"] if m in have]
        if task.get("models"):           # the owner chose the brain: only what the device has of it
            cfg["models"] = ours or cfg["models"]
        else:                            # the project's models first, then the device's own free models
            cfg["models"] = ours + [m for m in have if m not in ours] or cfg["models"]
        executor.extra_paths = list(task["files"]) + list(task["accept"])     # its files go with the task
    resting = quota_resting(con, prow["id"], getattr(executor, "worker", ""))
    if resting and any(m not in resting for m in cfg["models"]):
        cfg["models"] = [m for m in cfg["models"] if m not in resting]   # a model at its limit: no task tries it
    hist = [dict(a) for a in db.finished_attempts(con, t["id"])]
    n = len(db.attempts(con, t["id"])) + 1
    model = choose_model(cfg["models"], hist, task["per_model"])
    if model is None:
        db.set_state(con, t["id"], "needs_owner", "все модели исчерпали свою долю попыток")
        return "stuck"
    branch = f"jc/{task['key']}-{n}"
    wt = os.path.join(project.wt_root(prow["name"]), f"{task['key']}-{n}")
    with gitops.integ_lock(prow["name"], wait=1800):      # other slots may be merging right now
        integ = gitops.ensure_integration(prow["path"], prow["base"], prow["integration"],
                                          project.wt_root(prow["name"]))
        base = gitops.new_worktree(prow["path"], prow["integration"], wt, branch)
    # П2: приёмочные тесты, которые уже проходят на текущей интеграции, ничего не проверяют. Проверяем только
    # до первой засчитываемой попытки: quota и interrupted в счёт не идут, rejected идёт.
    if (not task.get("allow_green") and not any(a["outcome"] not in NOT_BUDGET for a in hist)
            and prework_green(cfg, task["accept"], wt, e)):
        why = "приёмочные тесты проходят ещё до работы: проверять нечего"
        gitops.remove_worktree(prow["path"], wt)
        db.set_state(con, t["id"], "needs_owner", why)
        log(f"{task['key']}: {why}")
        return "stuck"
    worker = getattr(executor, "worker", "")              # a JARVIS Network device, or '' for this computer
    cur = con.execute("insert into attempt(task_id, n, model, branch, worktree, base_commit, started, pid, worker) "
                      "values (?,?,?,?,?,?,?,?,?)", (t["id"], n, model, branch, wt, base, conf.now(), os.getpid(), worker))
    aid = cur.lastrowid
    db.set_state(con, t["id"], "running", f"попытка {n}, {model}")
    db.event(con, "attempt", prow["id"], t["id"], aid, n=n, model=model, branch=branch, worker=worker)
    log(f"{task['key']}: попытка {n}, исполнитель {model}" + (f" на {worker}" if worker else ""))
    # get the brain ready: Modal is woken under its budget guard, a local model must be loaded in the router
    prep = preparer if preparer is not None else (runner.prepare if executor is runner.execute else None)
    wake = 0.0
    if prep:
        pr = prep(model, e, con)
        wake = float(pr.get("wake") or 0)
        if model.startswith("modal/") and wake:
            db.event(con, "modal", prow["id"], t["id"], aid, secs=0, wake=wake)
        if not pr["ok"]:
            fb = f"Мозг {model} не готов: {pr['error']}"
            _finish(con, aid, "quota" if pr.get("quota") else "executor_error", "brain", {}, fb, "", 0, 0.0)
            gitops.remove_worktree(prow["path"], wt)
            log(f"{task['key']}: {fb}")
            _after_failure(con, prow, db.task_row(con, t["id"]), cfg["models"], fb)
            return "quota"
    os.makedirs(os.path.join(wt, ".jc"), exist_ok=True)
    with open(os.path.join(wt, ".jc", "TASK.md"), "w", encoding="utf-8", newline="\n") as f:
        f.write(packet.build(task, cfg, wt, hist))
    guard = cfg.get("guard_owner_checkout", True)
    owner_before = gitops.porcelain(prow["path"]) if guard else ""

    def on_session(sid):
        con.execute("update attempt set session=? where id=?", (sid, aid))

    res = executor(wt, packet.message(task), model, f"jc {prow['name']}/{task['key']} #{n}",
                   int(cfg["timeouts"].get("executor", 1200)), on_session=on_session, e=e)
    owner_after = gitops.porcelain(prow["path"]) if guard else ""
    if model.startswith("modal/"):                  # GPU time for the month's budget guard
        db.event(con, "modal", prow["id"], t["id"], aid, secs=float(res.get("secs") or 0), wake=0)
    db.event(con, "executor", prow["id"], t["id"], aid, secs=res.get("secs"), tokens=res.get("tokens"),
             tools=len(res.get("tools") or []), error=(res.get("error") or "")[:500], quota=bool(res.get("quota")))
    eol = gitops.normalize_eol(wt, base)        # CRLF written over LF files is not a change of the task
    if eol:
        db.event(con, "eol", prow["id"], t["id"], aid, files=eol)
    gitops.commit_all(wt, f"jc: {task['key']} попытка {n} ({model})")
    ch = gitops.changes(wt, base)
    report = res.get("text") or ""
    secs = float(res.get("secs") or 0)
    # a provider that went away mid-work (quota, the router down) leaves half a change: it is not judged, the task
    # waits and the attempt does not count
    if res.get("error") and (not ch["files"] or res.get("quota")):
        outcome = "quota" if res.get("quota") else "executor_error"
        fb = f"Исполнитель {model} не отработал: {res['error'][:500]}"
        _finish(con, aid, outcome, outcome, {}, fb, report, int(res.get("tokens") or 0), secs)
        db.score(con, model, "executor", False, False, True, secs)
        gitops.remove_worktree(prow["path"], wt)
        log(f"{task['key']}: {fb}")
        _after_failure(con, prow, db.task_row(con, t["id"]), cfg["models"], fb)
        return outcome

    db.set_state(con, t["id"], "verifying", f"попытка {n}: проверки")
    problems = gates.g0(task, cfg, ch, owner_before, owner_after)
    info, tail = {"g0": list(problems)}, ""
    if not problems:
        p1, tail = gates.g1(cfg, wt)
        info["g1"] = p1
        problems += p1
    pending = pending_tests(con, prow, task["key"])
    if not problems:
        p2, tail = gates.g2(task, cfg, wt, pending=pending)
        info["g2"] = p2
        problems += p2
    sig = gates.signature(problems, tail)
    db.event(con, "gates", prow["id"], t["id"], aid, ok=not problems, problems=problems,
             files=[f["path"] for f in ch["files"]], lines=ch["lines"])
    first = not [a for a in hist if a["outcome"] not in NOT_BUDGET]
    if problems:
        fb = packet.feedback(problems, tail)
        _finish(con, aid, "rejected", sig, info, fb, report, int(res.get("tokens") or 0), secs)
        db.score(con, model, "executor", False, first, False, secs)
        gitops.remove_worktree(prow["path"], wt)
        log(f"{task['key']}: не принято — " + "; ".join(problems)[:300])
        _after_failure(con, prow, db.task_row(con, t["id"]), cfg["models"], "; ".join(problems))
        return "rejected"

    if cfg.get("review") != "off":
        # В3 — the second opinion: another model reads the change after the tests passed
        db.set_state(con, t["id"], "verifying", f"попытка {n}: второе мнение")
        rv = review.review(task, cfg, wt, base, model, e, asker=reviewer)
        info["g3"] = {k: rv[k] for k in ("verdict", "model", "fixes", "risks", "error")}
        db.event(con, "review", prow["id"], t["id"], aid, model=rv["model"], verdict=rv["verdict"],
                 fixes=rv["fixes"], risks=rv["risks"], error=rv["error"][:500])
        if rv["model"]:
            db.score(con, rv["model"], "reviewer", rv["verdict"] == "accept", False, False, 0.0)
        if rv["verdict"] == "fix":
            problems = [f"второе мнение ({rv['model']}): исправить"] + [f"{i}) {f}" for i, f in enumerate(rv["fixes"], 1)]
            fb = packet.feedback(problems, "")
            _finish(con, aid, "rejected", "review|" + "|".join(sorted(rv["fixes"]))[:200], info, fb, report,
                    int(res.get("tokens") or 0), secs)
            db.score(con, model, "executor", False, first, False, secs)
            gitops.remove_worktree(prow["path"], wt)
            log(f"{task['key']}: второе мнение {rv['model']} — исправить: " + "; ".join(rv["fixes"])[:300])
            _after_failure(con, prow, db.task_row(con, t["id"]), cfg["models"], "; ".join(problems))
            return "rejected"
        if rv["verdict"] is None:
            if cfg.get("review") == "required":
                fb = f"Проверяющие не ответили: {rv['error'][:400]}"
                _finish(con, aid, "quota", "no_review", info, fb, report, int(res.get("tokens") or 0), secs)
                gitops.remove_worktree(prow["path"], wt)
                db.set_state(con, t["id"], "waiting_quota", "второе мнение обязательно, а проверяющие недоступны")
                log(f"{task['key']}: ждёт — {fb}")
                return "quota"
            log(f"{task['key']}: без второго мнения — {rv['error'][:200]}")
        else:
            log(f"{task['key']}: второе мнение {rv['model']} — принять"
                + (f"; риски: {'; '.join(rv['risks'])[:200]}" if rv["risks"] else ""))

    p_after, tail_after = [], ""
    # merge, the check after it and the revert are one step for the other slots (JARVIS Network)
    with gitops.integ_lock(prow["name"], wait=1800):
        integ_before = gitops.head(integ)
        ok, merged = gitops.merge(integ, branch, f"jc: принято {task['key']} (попытка {n}, {model})")
        if ok and integ_before != base:
            # the integration branch moved during the attempt: the merged whole must pass the tests too (§8, откат)
            p_after, tail_after = gates.g2(task, cfg, integ, pending=pending)
            if p_after:
                gitops.revert_last_merge(integ, f"jc: откат {task['key']}: после слияния не прошли тесты")
    if not ok:
        fb = "Слияние с веткой интеграции не удалось:\n" + merged
        _finish(con, aid, "conflict", "conflict", info, fb, report, int(res.get("tokens") or 0), secs)
        gitops.remove_worktree(prow["path"], wt)
        _after_failure(con, prow, db.task_row(con, t["id"]), cfg["models"], "конфликт слияния")
        return "conflict"
    if integ_before != base:
        if p_after:
            fb = packet.feedback(["после слияния с другими задачами " + p for p in p_after], tail_after)
            _finish(con, aid, "reverted", gates.signature(p_after, tail_after), info, fb, report,
                    int(res.get("tokens") or 0), secs)
            db.event(con, "reverted", prow["id"], t["id"], aid)
            gitops.remove_worktree(prow["path"], wt)
            _after_failure(con, prow, db.task_row(con, t["id"]), cfg["models"], "откат после слияния")
            return "reverted"
    _finish(con, aid, "accepted", "", info, "", report, int(res.get("tokens") or 0), secs)
    db.score(con, model, "executor", True, first, False, secs)
    db.event(con, "merged", prow["id"], t["id"], aid, commit=merged, model=model, n=n)
    gitops.remove_worktree(prow["path"], wt)
    db.set_state(con, t["id"], "accepted", f"попытка {n}, {model}")
    log(f"{task['key']}: принято (попытка {n}, {model})")
    return "accepted"


def run(con, name: str, executor=None, only: str | None = None, max_tasks: int | None = None, log=print,
        reviewer=None, planner_asker=None, red_check=None, preparer=None, worker: str = "", slot: str = "") -> dict:
    """Lead the project's tasks. With `worker` this run is a JARVIS Network slot: its attempts are executed by
    that device (network.remote), its own lock lets it work next to the other runs of the project, and it stops
    when the device goes away. With `slot` it is a local slot (owner, 1.12.2026: «Запусти несколько независимых
    локальных потоков исполнения»): executors here, its own lock, the same atomic claim and integration lock."""
    from . import notify
    log = stamped_log(notify.tee(log, f"{name}{'@' + (worker or slot) if worker or slot else ''}"))
    prow = db.project(con, name)
    if not prow:
        raise ValueError(f"нет проекта {name}")
    cfg = conf.load_project_config(prow["path"], prow["name"])
    lk = lock(name, worker or slot)
    try:
        e = None
        if worker:
            from . import network
            executor = executor or network.remote(worker, cfg.get("network_paths"))
        elif executor is None:
            e = runner.env(cfg["models"][0])
            e["JC_PRIVACY"] = cfg.get("privacy") or "no-train"          # what the batch executor may send to the swarm
            log("сервер OpenCode: " + runner.ensure_service(e))
        recover(con, prow, e, log)
        done = 0
        while True:
            prow = db.project(con, name)
            if prow["paused"]:
                log("проект на паузе")
                break
            if worker and not network.available(worker):
                log(f"воркер {worker} не на связи или на паузе — слот закрыт")
                break
            t = next_task(con, prow, only)
            if not t:
                break
            while True:
                attempt(con, prow, cfg, t, executor, e, log, reviewer, preparer)
                t = db.task_row(con, t["id"])
                if t["state"] in DONE or db.project(con, name)["paused"]:
                    break
                if worker and not network.available(worker):
                    break
            con.execute("update task set claim_pid=0 where id=? and claim_pid=?", (t["id"], os.getpid()))
            if t["state"] == "accepted" and cfg["merge"] == "auto":
                promote(con, prow, cfg, log)
            if (t["state"] == "needs_owner" and cfg.get("replan", True) and not t["parent"]
                    and not t["replans"]):
                # the missing rung of the ladder: a task that every executor failed is re-planned smaller once
                try:
                    planner.split(con, prow, task_dict(t), cfg, asker=planner_asker, red_check=red_check, log=log)
                except planner.PlanError as ex:
                    log(f"{t['key']}: перепланировать не вышло — ждёт владельца ({str(ex)[:200]})")
            done += 1
            if max_tasks and done >= max_tasks:
                break
        summary = summarize(con, prow)
        if cfg["merge"] != "auto" and summary["all_accepted"] and summary["tasks"]:   # "auto": promoted per task
            log(f"все задачи приняты; в {prow['base']} — по вашему слову: jarvis-code accept {name}")
        return summary
    finally:
        con.execute("update task set claim_pid=0 where claim_pid=?", (os.getpid(),))
        unlock(lk)


SMOKE = ("import jarvis_code.__main__, jarvis_code.orchestrator, jarvis_code.planner, jarvis_code.control, "
         "jarvis_code.autopilot, jarvis_code.navigator")


def smoke(path: str, name: str) -> str:
    """A project that is JARVIS Code itself runs from its checkout: after a promotion the new code must start —
    import every module and run `status` against the real database. "" — it works (or this is not JARVIS Code)."""
    if not os.path.isfile(os.path.join(path, "jarvis_code", "__main__.py")):
        return ""
    python = conf.VENV_PYTHON if os.path.exists(conf.VENV_PYTHON) else sys.executable
    env = dict(os.environ, PYTHONPATH=path, JC_HOME=conf.HOME, PYTHONIOENCODING="utf-8")
    for argv in ([python, "-c", SMOKE], [python, "-m", "jarvis_code", "status", name]):
        rc, out = procs.run(argv, cwd=path, timeout=180, env=env)
        if rc != 0:
            return f"{' '.join(argv[1:3])}: код {rc}: {out.strip()[-600:]}"
    return ""


def promote(con, prow, cfg: dict, log=print, check=smoke) -> str:
    """The "auto" mode: every accepted task goes into the base branch at once, so the next run already works with
    it — this is how the live JARVIS Code (C:\\work\\jarvis-code) improves itself. A task the executors could not
    do (needs_owner, a split parent) was never merged and does not hold back the rest. The owner's (the architect's)
    commits on the base made while the run worked come into the integration branch first, as the next run would
    bring them (1.12.2026: an architect's commit held an accepted task out of the base until the next run); they
    conflict — nothing changes and the next run tries again.

    Rollback: the new code of JARVIS Code that does not start (check) puts the base back where it was, reverts the
    promoted task merges on the integration branch and gives those tasks to the review with the reason."""
    with gitops.integ_lock(prow["name"], wait=1800):     # slots promote one after another
        prev = gitops.head(prow["path"])
        try:
            integ = gitops.ensure_integration(prow["path"], prow["base"], prow["integration"],
                                              project.wt_root(prow["name"]))
            if gitops.sync_with_base(integ, prow["base"]):
                log(f"режим «сама»: в ветку интеграции взяты новые коммиты {prow['base']}")
            commit = gitops.accept_to_main(prow["path"], prow["base"], prow["integration"],
                                           shared=not cfg.get("guard_owner_checkout", True))
        except gitops.GitError as ex:
            log(f"режим «сама»: {prow['base']} пока не обновлена — {str(ex)[:300]}")
            return ""
        problem = check(prow["path"], prow["name"]) if commit != prev else ""
        if not problem:
            db.event(con, "main", prow["id"], commit=commit, prev=prev, mode="auto", check="ok")
            log(f"режим «сама»: {prow['base']} обновлена {prev[:8]} → {commit[:8]}, новый код запускается")
            return commit
        gitops.git(["reset", "--hard", prev], prow["path"])
        integ = gitops.ensure_integration(prow["path"], prow["base"], prow["integration"],
                                          project.wt_root(prow["name"]))
        keys = []
        for line in gitops.git(["log", "--first-parent", "--format=%H %s", f"{prev}..{commit}"], integ).splitlines():
            sha, _, subject = line.partition(" ")
            m = re.match(r"jc: принято ([^\s:]+)", subject)
            if m:
                gitops.git(["revert", "--no-edit", "-m", "1", sha], integ)
                gitops.git(["commit", "--amend", "-q", "-m", f"jc: откат {m.group(1)}: новый код не запустился"],
                           integ)
                keys.append(m.group(1))
    for r in db.tasks(con, prow["id"]):
        if r["key"] in keys:
            db.set_state(con, r["id"], "needs_owner", f"откат: после принятия новый код не запустился — {problem[:300]}")
    db.event(con, "rollback", prow["id"], commit=commit, prev=prev, tasks=keys, problem=problem[:1000])
    log(f"режим «сама»: новый код {commit[:8]} не запустился — {prow['base']} возвращена на {prev[:8]}, "
        f"откачены {', '.join(keys) or 'нет задач'}: {problem[:200]}")
    return ""


def summarize(con, prow) -> dict:
    rows = db.tasks(con, prow["id"])
    by = {}
    for r in rows:
        by.setdefault(r["state"], []).append(r["key"])
    return {"tasks": len(rows), "by_state": by, "all_accepted": bool(rows) and all(r["state"] == "accepted" for r in rows)}


def accept(con, name: str) -> str:
    prow = db.project(con, name)
    if not prow:
        raise ValueError(f"нет проекта {name}")
    cfg = conf.load_project_config(prow["path"], prow["name"])
    commit = gitops.accept_to_main(prow["path"], prow["base"], prow["integration"],
                                   shared=not cfg.get("guard_owner_checkout", True))
    db.event(con, "main", prow["id"], commit=commit, mode="owner")
    return commit


def retry(con, name: str, key: str, extra: int = 2) -> None:
    prow = db.project(con, name)
    row = con.execute("select * from task where project_id=? and key=?", (prow["id"], key)).fetchone()
    if not row:
        raise ValueError(f"нет задачи {key}")
    used = len([a for a in db.finished_attempts(con, row["id"]) if a["outcome"] not in NOT_BUDGET])
    con.execute("update task set budget=? where id=?", (used + extra, row["id"]))
    db.set_state(con, row["id"], "ready", f"владелец дал ещё {extra} попытки")
