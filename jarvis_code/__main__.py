"""jarvis-code — разработка на бесплатных моделях поверх OpenCode (docs/RFC-JARVIS-Code.md).

    jarvis-code new <имя> "<идея>" [--path ПАПКА] [--merge owner|auto]   новый проект с нуля
    jarvis-code init <имя> [--path ПАПКА]                                существующий git-репозиторий
    jarvis-code plan <имя> --file plan.json                              задачи и приёмочные тесты из плана
    jarvis-code task <имя> <ключ> --title … --goal … [--files a,b] [--accept tests/acceptance/x.py] [--depends k]
    jarvis-code run <имя> [--task КЛЮЧ] [--max N] [--log ФАЙЛ]            вести задачи
    jarvis-code status [<имя>]                                           где что
    jarvis-code accept <имя>                                             принятое — в основную ветку (ваше слово)
    jarvis-code retry <имя> <ключ> [--extra 2]                           ещё попытки задаче, ждущей вас
    jarvis-code pause|resume <имя>
    jarvis-code stats                                                    счёт моделей
    jarvis-code service start|stop|status|pair                           фоновый сервер OpenCode этого профиля
    jarvis-code ui [ПАПКА]                                               окно OpenCode на том же сервере
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys

from . import conf, db, orchestrator, planner, project, runner


CMD_SHIM = """@echo off
rem jarvis-code: development on free models on top of OpenCode (C:\\work\\local-ai\\jarvis_code\\README.md).
rem Bare `jarvis-code` opens the OpenCode window in the current folder; `jarvis-code --help` lists the commands.
setlocal
set "PYTHONPATH={root}"
set "JC_HOME={home}"
rem the folder it is run in must not shadow this jarvis_code (a checkout of jc-self or local-ai)
set "PYTHONSAFEPATH=1"
set "PYTHONIOENCODING=utf-8"
"{python}" -m jarvis_code %*
"""
SH_SHIM = """#!/bin/sh
# jarvis-code for Git Bash: the same command as jarvis-code.cmd (C:/work/local-ai/jarvis_code/README.md).
PYTHONPATH='{root}' JC_HOME='{home}' PYTHONSAFEPATH=1 PYTHONIOENCODING=utf-8 exec '{python}' -m jarvis_code "$@"
"""


def install_commands(bin_dir: str | None = None) -> list:
    """`jarvis-code` for PowerShell and cmd (.cmd) and for Git Bash (a shell script without extension), in
    ~/.local/bin — the folder that already holds the owner's `opencode` command and is in his PATH."""
    bin_dir = bin_dir or os.path.join(os.path.expanduser("~"), ".local", "bin")
    os.makedirs(bin_dir, exist_ok=True)
    python = conf.VENV_PYTHON if os.path.exists(conf.VENV_PYTHON) else sys.executable
    out = []
    for name, text, nl in (("jarvis-code.cmd", CMD_SHIM.format(root=conf.ROOT, home=conf.HOME, python=python), "\r\n"),
                           ("jarvis-code", SH_SHIM.format(root=conf.ROOT.replace("\\", "/"),
                                                          home=conf.HOME.replace("\\", "/"),
                                                          python=python.replace("\\", "/")), "\n")):
        path = os.path.join(bin_dir, name)
        with open(path, "w", encoding="utf-8", newline=nl) as f:
            f.write(text)
        out.append(path)
    return out


def _list(value: str | None) -> list:
    return [x.strip() for x in (value or "").split(",") if x.strip()]


def _stamp(text):
    """One shared stamping rule for CLI and orchestrator events."""
    return orchestrator.stamp_line(text)


def _log(text: object) -> None:
    """The callback given to orchestrator.run: write one stamped line; nested calls keep the same callback."""
    print(_stamp(text), flush=True)


def _print_status(con, name: str | None) -> None:
    from . import control
    rows = [db.project(con, name)] if name else con.execute("select * from project order by id").fetchall()
    if not rows or rows[0] is None:
        print("проектов нет" if not name else f"нет проекта {name}")
        return
    for p in rows:
        cfg = conf.load_project_config(p["path"], p["name"])
        print(f"■ {p['name']} — {p['path']} (в {p['base']} сливает: {'сама' if cfg['merge'] == 'auto' else 'по вашему слову'})"
              + (" — ПАУЗА" if p["paused"] else ""))
        cycle = control.status_line(p["name"])
        if cycle:
            print(cycle)
        for t in db.tasks(con, p["id"]):
            atts = db.attempts(con, t["id"])
            last = atts[-1] if atts else None
            tail = f"; последняя попытка {last['n']} {last['model']}: {last['outcome'] or 'идёт'}" if last else ""
            print(f"  {t['key']:<16} {t['state']:<14} {t['title'][:50]}{tail}")
            if t["state"] in ("needs_owner", "waiting_quota") and t["why"]:
                print(f"      ↳ {t['why'][:300]}")


def main(argv=None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(prog="jarvis-code", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd")
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv:                                     # bare `jarvis-code`: the window in this folder, like `claude`
        argv = ["ui"]
    s = sub.add_parser("new")
    s.add_argument("name"); s.add_argument("idea"); s.add_argument("--path"); s.add_argument("--merge", default="owner")
    s = sub.add_parser("init")
    s.add_argument("name"); s.add_argument("--path", default=".")
    s.add_argument("--test", help="команда тестов проекта, например «python -m pytest icg/tests -q»")
    s.add_argument("--own", action="store_true", help="папку правит только JARVIS Code: следить, чтобы исполнитель её не трогал")
    brain_help = ("мозг задач: heretic (120B на Modal), abliterated (локальная Qwen3-Coder-30B), heretic-local, "
                  "big-pickle, deepseek, smart или provider/model; несколько — через запятую, по порядку замен")
    s = sub.add_parser("plan", help="черновик плана из просьбы словами, или готовый план из --file")
    s.add_argument("name"); s.add_argument("request", nargs="?"); s.add_argument("--file")
    s.add_argument("--request-file", help="длинная просьба из файла (UTF-8)")
    s.add_argument("--brain", help=brain_help)
    s = sub.add_parser("approve", help="утвердить черновик плана (последний или --id)")
    s.add_argument("name"); s.add_argument("--id"); s.add_argument("--run", action="store_true")
    s = sub.add_parser("do", help="просьба словами → план → (с --yes) утверждение и работа")
    s.add_argument("name"); s.add_argument("request"); s.add_argument("--yes", action="store_true")
    s.add_argument("--log"); s.add_argument("--brain", help=brain_help)
    s = sub.add_parser("brain", help="сменить мозг задач, которые ещё не сделаны")
    s.add_argument("name"); s.add_argument("tasks", help="ключи через запятую или * — все"); s.add_argument("models", help=brain_help)
    s = sub.add_parser("plans")
    s.add_argument("name")
    s = sub.add_parser("task")
    s.add_argument("name"); s.add_argument("key"); s.add_argument("--title", required=True)
    s.add_argument("--goal", required=True); s.add_argument("--files"); s.add_argument("--accept")
    s.add_argument("--depends"); s.add_argument("--budget", type=int); s.add_argument("--allow-deps", action="store_true")
    s.add_argument("--per-model", type=int, help="попыток одной модели на эту задачу (по умолчанию 2)")
    s.add_argument("--max-files", type=int); s.add_argument("--max-lines", type=int)
    s.add_argument("--critical", action="store_true", help="второе мнение обязательно")
    s.add_argument("--models", help="мозг этой задачи: heretic, abliterated, big-pickle, … через запятую")
    s.add_argument("--kind", choices=("feature", "fix", "refactor", "test", "docs", "chore"), default="feature",
                  help="тип задачи")
    s = sub.add_parser("run")
    s.add_argument("name"); s.add_argument("--task"); s.add_argument("--max", type=int); s.add_argument("--log")
    s.add_argument("--worker", default="", help="слот JARVIS Network: попытки выполняет это устройство")
    s.add_argument("--slot", default="", help="ещё один местный поток: свой замок, задачи — атомарным захватом")
    s = sub.add_parser("network", help="JARVIS Network: сервис мастера, приглашения воркеров, кто на связи")
    s.add_argument("action", choices=("serve", "invite", "status", "revoke"))
    s.add_argument("name", nargs="?", help="для invite: имя устройства, например «Домашний ПК»")
    s.add_argument("--owner", default="owner", help="чьё устройство: owner, family или имя коллеги")
    s.add_argument("--projects", default="", help="проекты, которые получает воркер: через запятую или *")
    s.add_argument("--tailscale-key", default="", help="ключ авторизации Tailscale: вход в сеть без логина")
    s.add_argument("--share", default="", help="ссылка Tailscale «Share node» на этот компьютер — для человека вне "
                                               "вашей сети Tailscale (коллеги): однострочник откроет её сам")
    s = sub.add_parser("status")
    s.add_argument("name", nargs="?")
    for c in ("accept", "pause", "resume"):
        sub.add_parser(c).add_argument("name")
    s = sub.add_parser("retry")
    s.add_argument("name"); s.add_argument("key"); s.add_argument("--extra", type=int, default=2)
    s = sub.add_parser("stats")
    s.add_argument("--project", help="имя проекта; по умолчанию — все проекты")
    s.add_argument("--by", default=None, help="измерения через запятую: model,kind,lang,project")
    s = sub.add_parser("control", help="управляющий цикл: один заход (его зовёт автопилот каждые 10 минут)")
    s.add_argument("name")
    s.add_argument("--adopt", help="принять уже открытые задачи проекта как текущую цель с этим текстом")
    s = sub.add_parser("service")
    s.add_argument("action", choices=("start", "stop", "status", "pair"))
    s = sub.add_parser("ui", help="окно OpenCode на сервере JARVIS Code в папке (по умолчанию — текущей)")
    s.add_argument("path", nargs="?", default=".")
    s.add_argument("--brain", help="мозг окна: heretic, abliterated, big-pickle, … (по умолчанию Big Pickle)")
    sub.add_parser("install", help="поставить команду jarvis-code для PowerShell, cmd и Git Bash")
    try:
        a = ap.parse_args(argv)
    except SystemExit as ex:
        return int(ex.code) if isinstance(ex.code, int) else 2
    if not a.cmd:
        ap.print_help()
        return 0
    if a.cmd == "install":
        for path in install_commands():
            print(f"команда: {path}")
        return 0

    if a.cmd == "service":
        e = runner.env()
        if a.action == "pair":
            runner.ensure_service(e)
            rc, out = runner.opencode(["pair"], e, timeout=60)
            print(out.strip())
        elif a.action == "start":
            print(runner.ensure_service(e))
        else:
            print(runner.service(a.action, e))
        return 0
    if a.cmd == "ui":
        models = conf.resolve_models(a.brain or "") or [conf.DEFAULT_MODELS[0]]
        model = models[0]
        e = runner.env(model)
        con = db.connect()
        try:
            ready = runner.prepare(model, e, con)        # Modal: budget guard and wake-up; local: is it loaded
            if not ready["ok"]:
                print(f"ошибка: мозг {model} не готов — {ready['error']}", file=sys.stderr)
                return 1
            if model.startswith("modal/"):
                db.event(con, "modal", None, secs=0, wake=float(ready.get("wake") or 0), ui=True)
        finally:
            con.close()
        url = runner.ensure_service(e)
        path = os.path.abspath(a.path)
        e["PWD"] = path
        argv = [conf.OPENCODE, "--auto"]
        if a.brain:
            # the window has no model flag: a session is created with the brain and the agent `jarvis`, then opened
            provider, _, mid = model.partition("/")
            body = json.dumps({"title": "JARVIS Code", "agent": "jarvis",
                               "model": {"providerID": provider, "id": mid}, "location": {"directory": path}})
            rc, out = runner.opencode(["api", "session.create", "--data", body], e, cwd=path, timeout=120)
            m = re.search(r'"id"\s*:\s*"(ses_[^"]+)"', out or "")
            if not m:
                print(f"ошибка: сессия с мозгом {model} не создалась: {(out or '')[-300:]}", file=sys.stderr)
                return 1
            argv += ["-s", m.group(1)]
        print(f"OpenCode на сервере {url}, папка {path}, мозг {model}", file=sys.stderr)
        return subprocess.call(argv, cwd=path, env=e)

    con = db.connect()
    try:
        if a.cmd == "new":
            p = project.create(con, a.name, a.idea, a.path, a.merge)
            print(f"проект {a.name}: {p['path']}; дальше — план: jarvis-code plan {a.name} --file plan.json")
        elif a.cmd == "init":
            p = project.init_existing(con, a.name, a.path, a.test, shared=not a.own)
            print(f"проект {a.name}: {p['path']}, основная ветка {p['base']}")
        elif a.cmd == "plan":
            p = db.project(con, a.name)
            if not p:
                raise ValueError(f"нет проекта {a.name}")
            if a.file:
                with open(a.file, encoding="utf-8-sig") as f:
                    plan = json.load(f)
                ids = project.import_plan(con, p, plan)
                print(f"задач добавлено: {len(ids)}")
            elif a.request or a.request_file:
                request = a.request
                if a.request_file:
                    with open(a.request_file, encoding="utf-8-sig") as f:
                        request = f.read()
                draft = planner.make(con, p, request, conf.load_project_config(p["path"], p["name"]),
                                     brain=_list(a.brain), log=_log)
                print(planner.summary_md(draft))
                print(f"\nчерновик {draft['id']}; утвердить: jarvis-code approve {a.name} [--run]")
            else:
                raise ValueError("нужна просьба словами или --file plan.json")
        elif a.cmd == "approve":
            p = db.project(con, a.name)
            if not p:
                raise ValueError(f"нет проекта {a.name}")
            draft = planner.approve(con, p, a.id)
            print(f"план {draft['id']} утверждён: задач {len(draft['plan']['tasks'])}")
            if a.run:
                summary = orchestrator.run(con, a.name)
                print(_stamp("итог: " + ", ".join(f"{k}: {len(v)}" for k, v in summary["by_state"].items())))
        elif a.cmd == "do":
            p = db.project(con, a.name)
            if not p:
                raise ValueError(f"нет проекта {a.name}")
            if a.log:
                os.makedirs(os.path.dirname(os.path.abspath(a.log)), exist_ok=True)
                sys.stdout = sys.stderr = open(a.log, "a", encoding="utf-8", buffering=1)
                print(_stamp(f"== {conf.now()} do: {a.request}"))
            draft = planner.make(con, p, a.request, conf.load_project_config(p["path"], p["name"]),
                                 brain=_list(a.brain))
            print(planner.summary_md(draft))
            if not a.yes:
                print(f"\nчерновик {draft['id']}; утвердить и сделать: jarvis-code approve {a.name} --run")
            else:
                planner.approve(con, p, draft["id"])
                summary = orchestrator.run(con, a.name, log=_log)
                print(_stamp("итог: " + ", ".join(f"{k}: {len(v)}" for k, v in summary["by_state"].items())))
        elif a.cmd == "brain":
            p = db.project(con, a.name)
            if not p:
                raise ValueError(f"нет проекта {a.name}")
            changed = project.set_brain(con, p, "*" if a.tasks.strip() == "*" else _list(a.tasks), a.models)
            print(f"мозг {', '.join(conf.resolve_models(a.models))} — задачи: {', '.join(changed) or 'нет подходящих'}")
        elif a.cmd == "plans":
            for d in planner.drafts(a.name):
                print(f"{d['id']}  {d['status']:<9} {d['planner']:<22} задач {len(d['plan']['tasks'])}  {d['request'][:70]}")
        elif a.cmd == "task":
            p = db.project(con, a.name)
            if not p:
                raise ValueError(f"нет проекта {a.name}")
            limits = {k: v for k, v in (("files", a.max_files), ("lines", a.max_lines)) if v}
            project.add_task(con, p, a.key, a.title, a.goal, _list(a.files), _list(a.accept), _list(a.depends),
                             a.budget, a.allow_deps, a.per_model, limits, a.critical, models=_list(a.models),
                             kind=a.kind)
            print(f"задача {a.key} добавлена")
        elif a.cmd == "run":
            if a.log:
                os.makedirs(os.path.dirname(os.path.abspath(a.log)), exist_ok=True)
                sys.stdout = sys.stderr = open(a.log, "a", encoding="utf-8", buffering=1)
                print(_stamp(f"== {conf.now()}"))
            summary = orchestrator.run(con, a.name, only=a.task, max_tasks=a.max, worker=a.worker, slot=a.slot,
                                       log=_log)
            print(_stamp("итог: " + ", ".join(f"{k}: {len(v)}" for k, v in summary["by_state"].items())))
        elif a.cmd == "network":
            from . import network
            if a.action == "serve":
                network.serve()
            elif a.action == "invite":
                if not a.name:
                    raise ValueError("для приглашения нужно имя устройства")
                projects = "*" if a.projects.strip() == "*" else _list(a.projects)
                path = network.invite(a.name, a.owner, projects, a.tailscale_key, share=a.share)
                print(f"установщик: {path}\nОтправьте этот файл; на том компьютере — двойной щелчок и согласие на права "
                      f"администратора.\nИли одной строкой: {path[:-4]}.txt — её вставляют в PowerShell на том "
                      "компьютере.")
            elif a.action == "revoke":
                if not a.name:
                    raise ValueError("какое приглашение отозвать: jarvis-code network revoke <id из network status>")
                print(f"приглашение {a.name} отозвано: его ключ больше не действует" if network.revoke(a.name)
                      else f"нет приглашения {a.name}")
            else:
                print("\n".join(network.status_lines()) or "воркеров нет: jarvis-code network invite <имя>")
        elif a.cmd == "status":
            _print_status(con, a.name)
        elif a.cmd == "control":
            from . import control
            p = db.project(con, a.name)
            if not p:
                raise ValueError(f"нет проекта {a.name}")
            if a.adopt:
                keys = [r["key"] for r in db.tasks(con, p["id"]) if r["state"] in control.OPEN + ("needs_owner",)]
                control.adopt(a.name, a.adopt, keys)
                print(f"цель принята: {len(keys)} открытых задач")
            else:
                print(f"управляющий цикл {a.name}: {control.tick(a.name, con=con)}")
        elif a.cmd == "accept":
            commit = orchestrator.accept(con, a.name)
            print(f"основная ветка обновлена до {commit[:8]}")
        elif a.cmd in ("pause", "resume"):
            p = db.project(con, a.name)
            con.execute("update project set paused=? where id=?", (int(a.cmd == "pause"), p["id"]))
            db.event(con, a.cmd, p["id"])
            print("пауза" if a.cmd == "pause" else "продолжаю при следующем run")
        elif a.cmd == "retry":
            orchestrator.retry(con, a.name, a.key, a.extra)
            print(f"задаче {a.key} даны ещё {a.extra} попытки")
        elif a.cmd == "stats":
            from .mcp_server import stats_text
            print(stats_text(con, project=a.project, by=a.by))
        return 0
    except (ValueError, orchestrator.Locked, RuntimeError, planner.PlanError) as ex:
        print(f"ошибка: {ex}", file=sys.stderr)
        return 1
    finally:
        con.close()


if __name__ == "__main__":
    sys.exit(main())
