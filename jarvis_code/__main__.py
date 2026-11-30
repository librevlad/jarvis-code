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
import subprocess
import sys

from . import conf, db, orchestrator, project, runner


def _list(value: str | None) -> list:
    return [x.strip() for x in (value or "").split(",") if x.strip()]


def _print_status(con, name: str | None) -> None:
    rows = [db.project(con, name)] if name else con.execute("select * from project order by id").fetchall()
    if not rows or rows[0] is None:
        print("проектов нет" if not name else f"нет проекта {name}")
        return
    for p in rows:
        cfg = conf.load_project_config(p["path"], p["name"])
        print(f"■ {p['name']} — {p['path']} (в {p['base']} сливает: {'сама' if cfg['merge'] == 'auto' else 'по вашему слову'})"
              + (" — ПАУЗА" if p["paused"] else ""))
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
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("new")
    s.add_argument("name"); s.add_argument("idea"); s.add_argument("--path"); s.add_argument("--merge", default="owner")
    s = sub.add_parser("init")
    s.add_argument("name"); s.add_argument("--path", default=".")
    s.add_argument("--test", help="команда тестов проекта, например «python -m pytest icg/tests -q»")
    s.add_argument("--own", action="store_true", help="папку правит только JARVIS Code: следить, чтобы исполнитель её не трогал")
    s = sub.add_parser("plan")
    s.add_argument("name"); s.add_argument("--file", required=True)
    s = sub.add_parser("task")
    s.add_argument("name"); s.add_argument("key"); s.add_argument("--title", required=True)
    s.add_argument("--goal", required=True); s.add_argument("--files"); s.add_argument("--accept")
    s.add_argument("--depends"); s.add_argument("--budget", type=int, default=3); s.add_argument("--allow-deps", action="store_true")
    s = sub.add_parser("run")
    s.add_argument("name"); s.add_argument("--task"); s.add_argument("--max", type=int); s.add_argument("--log")
    s = sub.add_parser("status")
    s.add_argument("name", nargs="?")
    for c in ("accept", "pause", "resume"):
        sub.add_parser(c).add_argument("name")
    s = sub.add_parser("retry")
    s.add_argument("name"); s.add_argument("key"); s.add_argument("--extra", type=int, default=2)
    sub.add_parser("stats")
    s = sub.add_parser("service")
    s.add_argument("action", choices=("start", "stop", "status", "pair"))
    s = sub.add_parser("ui")
    s.add_argument("path", nargs="?", default=".")
    a = ap.parse_args(argv)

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
        e = runner.env()
        url = runner.ensure_service(e)
        path = os.path.abspath(a.path)
        e["PWD"] = path
        print(f"OpenCode на сервере {url}, папка {path}", file=sys.stderr)
        return subprocess.call([conf.OPENCODE, "--auto"], cwd=path, env=e)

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
            with open(a.file, encoding="utf-8-sig") as f:
                plan = json.load(f)
            ids = project.import_plan(con, p, plan)
            print(f"задач добавлено: {len(ids)}")
        elif a.cmd == "task":
            p = db.project(con, a.name)
            if not p:
                raise ValueError(f"нет проекта {a.name}")
            project.add_task(con, p, a.key, a.title, a.goal, _list(a.files), _list(a.accept), _list(a.depends),
                             a.budget, a.allow_deps)
            print(f"задача {a.key} добавлена")
        elif a.cmd == "run":
            if a.log:
                os.makedirs(os.path.dirname(os.path.abspath(a.log)), exist_ok=True)
                sys.stdout = sys.stderr = open(a.log, "a", encoding="utf-8")
                print(f"== {conf.now()}")
            summary = orchestrator.run(con, a.name, only=a.task, max_tasks=a.max)
            print("итог: " + ", ".join(f"{k}: {len(v)}" for k, v in summary["by_state"].items()))
        elif a.cmd == "status":
            _print_status(con, a.name)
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
            for r in con.execute("select * from model_stat order by passed*1.0/max(tries,1) desc, tries desc"):
                rate = r["passed"] / r["tries"] if r["tries"] else 0
                print(f"{r['model']:<40} {r['role']:<9} попыток {r['tries']:>3}  принято {rate:>4.0%}  с первой {r['first_pass']:>3}"
                      f"  ошибок {r['errors']:>3}  в среднем {r['secs'] / max(r['tries'], 1):>5.0f} с")
        return 0
    except (ValueError, orchestrator.Locked, RuntimeError) as ex:
        print(f"ошибка: {ex}", file=sys.stderr)
        return 1
    finally:
        con.close()


if __name__ == "__main__":
    sys.exit(main())
