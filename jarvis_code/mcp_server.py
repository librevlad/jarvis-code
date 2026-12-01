"""JARVIS Code as tools of the OpenCode window (P0, the interactive mode): the owner talks to the agent `jarvis`,
and the agent decides when to answer, read code, plan, run the executors or show the result. No own interface:
this is an MCP server (stdio, JSON-RPC, standard library only) in the jarvis-code OpenCode config, server name `jc`.

Long work never blocks a tool call: `do`, `approve` and `run` start `jarvis-code run` as a detached process and
return at once; `status` and `log` show how it goes. Planning answers in the call (minutes: Codex reads the code).
In an executor's worktree every tool refuses: an executor must not start orchestration from inside a task.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import traceback

from . import conf, control, db, orchestrator, planner, procs, project

PROTOCOL = "2025-06-18"


def log_path(name: str) -> str:
    os.makedirs(os.path.join(conf.PROFILE, "logs"), exist_ok=True)
    return os.path.join(conf.PROFILE, "logs", f"{name}.log")


def running(name: str) -> int:
    """PID of the orchestrator that holds the project's lock, or 0."""
    try:
        with open(os.path.join(conf.LOCK_DIR, f"{name}.lock"), encoding="utf-8") as f:
            pid = int(f.read().strip() or 0)
    except (OSError, ValueError):
        return 0
    return pid if procs.pid_alive(pid) else 0


def spawn_detached(cmdline: str, cwd: str) -> int:
    """Start a process that belongs to nobody here. OpenCode ends an MCP server together with its process tree
    when the conversation's turn is over (seen live 30.11.2026: the run died with an empty log), so a plain child
    does not survive. Win32_Process.Create starts it under the WMI host: outside OpenCode's tree and job."""
    ps = ("$si = New-CimInstance -ClassName Win32_ProcessStartup -ClientOnly -Property @{ShowWindow=[uint16]0}; "
          "$r = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{CommandLine=$env:JC_SPAWN_CMD; "
          "CurrentDirectory=$env:JC_SPAWN_CWD; ProcessStartupInformation=$si}; \"$($r.ReturnValue) $($r.ProcessId)\"")
    env = dict(os.environ, JC_SPAWN_CMD=cmdline, JC_SPAWN_CWD=cwd)
    out = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], env=env,
                         capture_output=True, timeout=120, creationflags=conf.NO_WINDOW)
    parts = out.stdout.decode("utf-8", "replace").split()
    if len(parts) < 2 or parts[0] != "0":
        raise RuntimeError(f"фоновый запуск не удался: {out.stdout.decode('utf-8', 'replace')[-200:]} "
                           f"{out.stderr.decode('utf-8', 'replace')[-300:]}")
    return int(parts[1])


def start_run(name: str) -> str:
    pid = running(name)
    if pid:
        return f"работа над {name} уже идёт (процесс {pid})"
    python = conf.VENV_PYTHON if os.path.exists(conf.VENV_PYTHON) else sys.executable
    # the environment travels in the command itself: a process made by WMI gets the user's default one
    sets = [f'set "PYTHONPATH={conf.ROOT}"', f'set "JC_HOME={conf.HOME}"', 'set "PYTHONIOENCODING=utf-8"']
    if os.environ.get("JC_PROFILE"):
        sets.append(f'set "JC_PROFILE={os.environ["JC_PROFILE"]}"')
    cmdline = ("cmd.exe /d /c " + "&& ".join(sets)
               + f'&& "{python}" -m jarvis_code run {name} --log "{log_path(name)}"')
    pid = spawn_detached(cmdline, conf.ROOT)
    return f"запущена работа над {name} (процесс {pid}); ход — jc_status и jc_log"


def project_for(con, name: str | None, cwd: str):
    if name:
        row = db.project(con, name)
        if not row:
            raise ValueError(f"нет проекта {name}")
        return row
    here = os.path.normcase(os.path.realpath(cwd))
    best = None
    for row in con.execute("select * from project"):
        p = os.path.normcase(os.path.realpath(row["path"]))
        if here == p or here.startswith(p + os.sep):
            if best is None or len(p) > len(os.path.normcase(os.path.realpath(best["path"]))):
                best = row
    if not best:
        raise ValueError(f"папка {cwd} не подключена к JARVIS Code: jc_init (существующий репозиторий) или jc_new")
    return best


STATE_WORDS = {"ready": "не начата, ждёт запуска", "rework": "на доработке, будет новая попытка",
               "running": "делается", "verifying": "проверяется", "accepted": "принята (в ветке интеграции)",
               "needs_owner": "ждёт решения владельца", "waiting_quota": "ждёт мозг или квоту",
               "cancelled": "отменена (разбита на части)", "draft": "черновик"}


def status_text(con, row) -> str:
    lines = [f"проект {row['name']} — {row['path']}, основная ветка {row['base']}"
             + (" — ПАУЗА" if row["paused"] else "")]
    cycle = control.status_line(row["name"])
    if cycle:
        lines.append(cycle)
    pid = running(row["name"])
    tasks = db.tasks(con, row["id"])
    waiting = [t["key"] for t in tasks if t["state"] in ("ready", "rework")]
    lines.append("сейчас: " + (f"идёт работа (процесс {pid})" if pid else
                               "ничего не запущено" + (f"; не начаты: {', '.join(waiting)} — запустить: jc_run"
                                                       if waiting else "")))
    for t in tasks:
        atts = db.attempts(con, t["id"])
        last = atts[-1] if atts else None
        extra = f"; попытка {last['n']} {last['model']}: {last['outcome'] or 'идёт'}" if last else ""
        lines.append(f"- {t['key']}: {STATE_WORDS.get(t['state'], t['state'])} — {t['title']}{extra}")
        if t["state"] in ("needs_owner", "waiting_quota") and t["why"]:
            lines.append(f"    причина: {t['why'][:300]}")
    accepted = [t["key"] for t in tasks if t["state"] == "accepted"]
    if accepted and not waiting and not pid:
        lines.append(f"в основную ветку {row['base']} принятое уходит по слову владельца: jc_accept")
    drafts = [d for d in planner.drafts(row["name"]) if d["status"] == "draft"]
    if drafts:
        lines.append(f"черновики планов, ждут утверждения: {', '.join(d['id'] for d in drafts)}")
    return "\n".join(lines)

_DIM_HEADERS = {"model": "модель", "kind": "тип", "lang": "язык", "project": "проект"}
_NUM_HEADERS = [("attempts", "попыток"), ("accepted", "принято"), ("%", "%"),
                ("first_try", "с первой"), ("rejected_gates", "отклонено проверками"),
                ("rejected_review", "вторым мнением"), ("errors", "ошибок"),
                ("avg_min", "мин"), ("avg_tokens", "токены")]


def _fmt_tokens(value) -> str:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return str(value)
    if f == int(f):
        return str(int(f))
    return repr(f)


def stats_text(con, project=None, by=("model", "kind", "lang")) -> str:
    if by is None:
        dims = ["model", "kind", "lang"]
    elif isinstance(by, str):
        dims = [x.strip() for x in by.split(",") if x.strip()]
    else:
        try:
            dims = list(by)
        except TypeError:
            raise ValueError("by must be an iterable of dimensions")
    rows = db.model_stats(con, project=project, by=dims)

    lines = []
    if not rows:
        lines.append("Нет данных")
    else:
        header = [_DIM_HEADERS[d] for d in dims] + [h for _, h in _NUM_HEADERS]
        lines.append("  ".join(header))
        for r in rows:
            cells = [str(r[d]) for d in dims]
            pct = (r["accepted"] / r["attempts"] * 100) if r["attempts"] else 0.0
            cells += [
                str(r["attempts"]),
                str(r["accepted"]),
                f"{pct:.0f}%",
                str(r["first_try"]),
                str(r["rejected_gates"]),
                str(r["rejected_review"]),
                str(r["errors"]),
                f"{r['avg_min']:.1f}",
                _fmt_tokens(r["avg_tokens"]),
            ]
            lines.append("  ".join(cells))

    reviewers = [r for r in con.execute(
        "select * from model_stat where role='reviewer' order by passed*1.0/max(tries,1) desc, tries desc")]
    if reviewers:
        lines.append("глобально (все проекты):")
        for r in reviewers:
            rate = r["passed"] / r["tries"] if r["tries"] else 0
            lines.append(f"{r['model']:<40} {r['role']:<9} попыток {r['tries']:>3}  принято {rate:>4.0%}  "
                         f"с первой {r['first_pass']:>3}  ошибок {r['errors']:>3}  "
                         f"в среднем {r['secs'] / max(r['tries'], 1):>5.0f} с")
    return "\n".join(lines)


# ---- tools -------------------------------------------------------------------------------------------------------
P_PROJECT = {"type": "string", "description": "имя проекта JARVIS Code; по умолчанию — проект текущей папки"}
P_BRAIN = {"type": "string", "description": "мозг задач: heretic (120B на Modal), abliterated (локальная), "
                                            "big-pickle, deepseek, smart; несколько через запятую"}
TOOLS = [
    ("network_invite", "Пригласить компьютер в JARVIS Network (коллегу или своё устройство): вернёт путь к установщику "
                       "(.cmd) — его отправляют человеку, на том компьютере двойной щелчок. projects — проекты, которые "
                       "это устройство получит, через запятую (или *); без проектов устройство подключится, но задач не "
                       "возьмёт. Спроси владельца, какие проекты дать.",
     {"name": {"type": "string", "description": "имя устройства или человека, например «ПК Пети»"},
      "projects": {"type": "string"}, "owner": {"type": "string", "description": "чьё устройство: family, colleague…"},
      "share": {"type": "string", "description": "ссылка Tailscale «Share node» на этот компьютер, если человек не в "
                                                 "сети Tailscale владельца"}},
     ["name"]),
    ("network_status", "Кто в JARVIS Network: устройства, на связи ли, их модели и ресурсы, проекты.", {}, []),
    ("network_revoke", "Отозвать приглашение устройства: его ключ сразу перестаёт действовать.",
     {"worker": {"type": "string", "description": "id из network_status"}}, ["worker"]),
    ("status", "Что с проектом: задачи, кто их делает, что ждёт владельца и почему, черновики планов.",
     {"project": P_PROJECT}, []),
    ("plan", "Составить план по просьбе владельца (Planner: контекст проекта, задачи с приёмочными тестами, проверка "
             "программой, критик). Ничего не запускает: вернёт черновик — покажи его владельцу коротко и спроси «делать?».",
     {"request": {"type": "string", "description": "просьба владельца своими словами, со всеми подробностями"},
      "brain": P_BRAIN, "project": P_PROJECT}, ["request"]),
    ("approve", "Утвердить черновик плана (по слову владельца) и запустить работу в фоне.",
     {"draft_id": {"type": "string", "description": "id черновика; по умолчанию последний"},
      "run": {"type": "boolean", "description": "сразу запустить (по умолчанию да)"}, "project": P_PROJECT}, []),
    ("do", "Просьба → план → утверждение → работа в фоне, без остановки на утверждение. Только когда владелец "
           "прямо сказал «делай» без показа плана.",
     {"request": {"type": "string"}, "brain": P_BRAIN, "project": P_PROJECT}, ["request"]),
    ("run", "Запустить в фоне работу над задачами проекта, которые готовы.", {"project": P_PROJECT}, []),
    ("log", "Хвост журнала фоновой работы.", {"project": P_PROJECT, "lines": {"type": "integer"}}, []),
    ("accept", "Принятое — в основную ветку владельца. Только по его прямому слову.", {"project": P_PROJECT}, []),
    ("brain", "Сменить мозг задач, которые ещё не сделаны.",
     {"tasks": {"type": "string", "description": "ключи через запятую или * — все"}, "models": P_BRAIN,
      "project": P_PROJECT}, ["tasks", "models"]),
    ("retry", "Дать ещё попытки задаче, которая ждёт владельца.",
     {"task": {"type": "string"}, "extra": {"type": "integer"}, "project": P_PROJECT}, ["task"]),
    ("init", "Подключить текущую папку (git-репозиторий) к JARVIS Code.",
     {"name": {"type": "string", "description": "имя проекта, по умолчанию — имя папки"},
      "test": {"type": "string", "description": "команда тестов, например «python -m pytest -q»"}}, []),
    ("new", "Новый проект с нуля в своей папке.",
     {"name": {"type": "string"}, "idea": {"type": "string"},
      "path": {"type": "string", "description": "папка; по умолчанию C:\\work\\<имя>"}}, ["name", "idea"]),
     ("stats", "Счёт моделей по попыткам: таблица по выбранным измерениям.",
      {"project": P_PROJECT,
       "by": {"type": "string", "description": "измерения через запятую: model,kind,lang,project (по умолчанию model,kind,lang)"}},
      []),
]


def call(name: str, args: dict, cwd: str) -> str:
    if os.path.normcase(os.path.realpath(cwd)).startswith(os.path.normcase(os.path.realpath(conf.WT_DIR))):
        raise PermissionError("инструменты JARVIS Code недоступны в копии кода исполнителя: делай свою задачу")
    con = db.connect()
    try:
        if name == "init":
            nm = args.get("name") or os.path.basename(os.path.realpath(cwd))
            row = project.init_existing(con, nm, cwd, args.get("test"), shared=True)
            return f"папка подключена как проект {nm}, основная ветка {row['base']}"
        if name == "new":
            row = project.create(con, args["name"], args["idea"], args.get("path"))
            return f"проект {args['name']}: {row['path']}"
        if name.startswith("network_"):                     # JARVIS Network: devices, not a project
            from . import network
            if name == "network_status":
                return "\n".join(network.status_lines()) or "устройств в сети нет"
            if name == "network_revoke":
                wid = args.get("worker") or ""
                return f"приглашение {wid} отозвано" if network.revoke(wid) else f"нет приглашения {wid}"
            if name == "network_invite":
                projects = args.get("projects") or ""
                projects = "*" if str(projects).strip() == "*" else [p.strip() for p in str(projects).split(",") if p.strip()]
                path = network.invite(args["name"], args.get("owner") or "colleague", projects,
                                      share=args.get("share") or "")
                return (f"установщик: {path}\nОтправьте этот файл; на том компьютере — двойной щелчок и согласие на права "
                        f"администратора. Или одной строкой для PowerShell: {path[:-4]}.txt. Отозвать — network_revoke.")
        if name == "stats":
            by = args.get("by")
            return stats_text(con, project=args.get("project"),
                             by=by if by is not None else ("model", "kind", "lang"))
        row = project_for(con, args.get("project"), cwd)
        cfg = conf.load_project_config(row["path"], row["name"])
        if name == "status":
            return status_text(con, row)
        if name in ("plan", "do"):
            draft = planner.make(con, row, args["request"], cfg, brain=conf.resolve_models(args.get("brain") or ""),
                                 log=lambda *_: None)
            text = planner.summary_md(draft) + f"\n\nчерновик {draft['id']}"
            if name == "plan":
                return text
            planner.approve(con, row, draft["id"])
            return text + "\n\n" + start_run(row["name"])
        if name == "approve":
            draft = planner.approve(con, row, args.get("draft_id"))
            text = f"план {draft['id']} утверждён, задач {len(draft['plan']['tasks'])}"
            return text + ("\n" + start_run(row["name"]) if args.get("run", True) else "")
        if name == "run":
            return start_run(row["name"])
        if name == "log":
            n = int(args.get("lines") or 40)
            try:
                with open(log_path(row["name"]), encoding="utf-8", errors="replace") as f:
                    tail = f.readlines()[-n:]
            except OSError:
                tail = ["журнала ещё нет"]
            return "".join(tail).strip() + "\n\n" + status_text(con, row)
        if name == "accept":
            commit = orchestrator.accept(con, row["name"])
            return f"основная ветка {row['base']} обновлена до {commit[:8]}"
        if name == "brain":
            keys = "*" if args["tasks"].strip() == "*" else [k.strip() for k in args["tasks"].split(",") if k.strip()]
            changed = project.set_brain(con, row, keys, args["models"])
            return f"мозг {', '.join(conf.resolve_models(args['models']))}: {', '.join(changed) or 'нет подходящих задач'}"
        if name == "retry":
            orchestrator.retry(con, row["name"], args["task"], int(args.get("extra") or 2))
            return f"задаче {args['task']} даны ещё попытки; запустить — jc_run"
        raise ValueError(f"нет инструмента {name}")
    finally:
        con.close()


# ---- the MCP protocol over stdio ----------------------------------------------------------------------------------
def tool_list() -> list:
    return [{"name": n, "description": d, "inputSchema": {"type": "object", "properties": props, "required": req}}
            for n, d, props, req in TOOLS]


def handle(msg: dict, cwd: str) -> dict | None:
    mid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
    if mid is None:                                  # notifications need no answer
        return None
    if method == "initialize":
        result = {"protocolVersion": params.get("protocolVersion") or PROTOCOL, "capabilities": {"tools": {}},
                  "serverInfo": {"name": "jarvis-code", "version": "0.4"}}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": tool_list()}
    elif method == "tools/call":
        try:
            text, error = call(params.get("name", ""), params.get("arguments") or {}, cwd), False
        except Exception as ex:                      # noqa: BLE001 — every failure is an answer, never a crash
            text, error = f"ошибка: {ex}", True
            if not isinstance(ex, (ValueError, PermissionError, planner.PlanError, orchestrator.Locked, RuntimeError)):
                text += "\n" + traceback.format_exc()[-1500:]
        result = {"content": [{"type": "text", "text": text}], "isError": error}
    else:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"unknown method {method}"}}
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def main() -> int:
    cwd = os.environ.get("JC_CWD") or os.getcwd()
    stdin = sys.stdin.buffer
    out = sys.stdout.buffer
    sys.stdout = sys.stderr                          # stray prints must not break the protocol stream
    for raw in iter(stdin.readline, b""):
        raw = raw.strip()
        if not raw:
            continue
        try:
            msg = json.loads(raw.decode("utf-8"))
        except ValueError:
            continue
        reply = handle(msg, cwd)
        if reply is not None:
            out.write(json.dumps(reply, ensure_ascii=False).encode("utf-8") + b"\n")
            out.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
