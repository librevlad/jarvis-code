"""Planner (RFC «JARVIS Code», Э2): a request in plain words → a plan the core can execute, checked by the program.

The model proposes; the program decides, as with execution:
1. context.build gathers a compact picture of the project (no model);
2. a planner model (Codex, the swarm router, an OpenCode model — the first that answers) returns one JSON plan;
3. validate() checks it without a model: schema, keys, dependencies without cycles, files that exist or are declared
   new, protected files untouched, an acceptance test for every task — and every acceptance test must FAIL on the
   current code (a test that already passes checks nothing);
4. problems go back to the same model with the list (two rounds), then the next model;
5. a critic — another model — looks for gaps; "исправить" gets one revision, which must pass validate() again;
6. the plan is saved as a draft; the owner approves it (`approve`) unless he asked for "do it" (`do --yes`).
`split()` re-plans a task that ran out of attempts: smaller subtasks, the last one keeps the original acceptance
tests, dependents follow it.
"""
from __future__ import annotations

import ast
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import time
import uuid

from . import conf, context, db, gates, gitops, procs, project, review, runner

DEFAULT_PLANNERS = ["codex", "swarm/smart", "opencode/big-pickle"]
DEFAULT_CRITICS = ["swarm/smart", "opencode/big-pickle", "opencode/deepseek-v4.1-flash-free", "codex"]
MAX_LIMIT = {"files": 20, "lines": 1500}
# Типы задач. Отсутствие "kind" у задачи означает feature; иное явное значение — ошибка плана.
KINDS = ("feature", "fix", "refactor", "test", "docs", "chore")

# python_of перенесён в gates; оставляем совместимое имя planner.python_of.
python_of = gates.python_of

SYSTEM = ("Ты — архитектор JARVIS Code. Превращаешь просьбу владельца в план маленьких проверяемых задач с "
          "приёмочными тестами. Ничего не меняешь в файлах. Отвечаешь одним JSON строго по правилам.")

RULES = """## Правила плана
1. Каждая задача — одна проверяемая цель. Обычный предел: {files} файлов и {lines} строк изменений; если задаче
   правда нужно больше, укажи ей "limits" (не больше 20 файлов и 1500 строк). Большое дели на несколько задач.
2. "files" — точные пути, которые задача может менять. Существующие файлы должны быть в проекте (см. карту кода);
   новые перечисли ещё и в "new_files". Защищённые файлы ({protected}) не планируй.
3. У каждой задачи — хотя бы один приёмочный тест в tests/acceptance/, текст тестов — в "acceptance_files".
   Тесты на pytest, детерминированные, без сети, без sleep и без случайности; импортируют код проекта по настоящим
   путям модулей (запуск из корня репозитория). Проверяют поведение, а не устройство кода. Покрывают крайние случаи
   из просьбы.
4. Каждый приёмочный тест ОБЯЗАН падать на текущем коде и проходить после задачи: программа это проверит.
   Исключение — задача без изменения поведения (переименование и т. п.): тогда "allow_green": true и причина в "goal".
5. "depends" — ключи задач, без которых эту не сделать; независимые задачи — без depends. Без циклов.
6. "goal" — что сделать и как это проверить, так, чтобы исполнитель без контекста справился: имена функций,
   форматы, сообщения об ошибках, коды выхода.
7. "critical": true — для кода, ошибка в котором опасна (деньги, ключи, данные владельца, удаление): тогда второе
   мнение обязательно.
8. Неясное — вопросом в "questions", а план — по лучшему пониманию, с допущениями в "assumptions".
9. Ключи задач — латиница, цифры, - _ . (до 40 символов), не повторяют уже занятые: {taken}.
10. "kind" — тип задачи: feature (по умолчанию), fix, refactor, test, docs или chore. Задача без этого поля — feature;
    другое значение — ошибка плана. При разбиении части наследуют тип исходной задачи, если не назвали свой.

## Формат ответа — только один блок ```json
{{"summary": "что будет сделано, 1–3 предложения",
 "questions": [], "assumptions": [],
 "acceptance_files": {{"tests/acceptance/test_<ключ>.py": "<текст теста>"}},
 "tasks": [{{"key": "…", "title": "…", "goal": "…", "files": ["…"], "new_files": ["…"],
            "accept": ["tests/acceptance/test_<ключ>.py"], "depends": [], "limits": {{}}, "critical": false,
            "kind": "feature"}}]}}"""

CRITIC_GUIDE = """Ты — критик плана JARVIS Code. Сверь план с просьбой и проектом. «исправить» ставь только если:
- просьба выполнена не полностью (чего-то из неё нет ни в одной задаче);
- приёмочные тесты слабые: пропускают явный крайний случай из просьбы или проверяют устройство, а не поведение;
- задача слишком велика или смешивает разные цели;
- задача меняет не те файлы или пропущены нужные;
- неверный порядок или зависимости.
Каждый пункт ИСПРАВИТЬ — конкретный: какая задача, что добавить или изменить."""


class PlanError(RuntimeError):
    pass


# ---- asking models ----------------------------------------------------------------------------------------------
def ask_codex(prompt: str, wt: str, timeout: int) -> str:
    """Codex in its read-only sandbox, profile `jarvis` (contractors/install.py); it may read the repository."""
    codex = shutil.which("codex.cmd") or os.path.join(os.environ.get("APPDATA", ""), "npm", "codex.cmd")
    if not os.path.exists(codex):
        raise RuntimeError("codex не установлен")
    work = os.path.join(conf.PROFILE, "tmp", "codex-" + uuid.uuid4().hex[:8])
    os.makedirs(work, exist_ok=True)
    task, answer, log = (os.path.join(work, n) for n in ("task.txt", "answer.txt", "codex.log"))
    with open(task, "w", encoding="utf-8") as f:
        f.write(prompt)
    line = (f'/d /s /c ""{codex}" exec -p jarvis --skip-git-repo-check --ephemeral -s read-only --color never '
            f'-C "{wt}" -o "{answer}" - < "{task}" > "{log}" 2>&1"')
    try:
        p = procs.popen(f"cmd.exe {line}", stdin=subprocess.DEVNULL)
        try:
            p.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            procs.kill_tree(p.pid)
            raise RuntimeError(f"codex не уложился в {timeout} с")
        text = open(answer, encoding="utf-8").read() if os.path.exists(answer) else ""
        if p.returncode or not text.strip():
            tail = open(log, encoding="utf-8", errors="replace").read()[-400:] if os.path.exists(log) else ""
            raise RuntimeError(f"codex: код {p.returncode}, ответа нет; {tail}")
        return text
    finally:
        for n in (task, answer, log):
            try:
                os.remove(n)
            except OSError:
                pass
        try:
            os.rmdir(work)
        except OSError:
            pass


def ask_opencode(model: str, prompt: str, wt: str, timeout: int, e: dict | None) -> str:
    os.makedirs(os.path.join(wt, ".jc"), exist_ok=True)
    with open(os.path.join(wt, ".jc", "PLAN.md"), "w", encoding="utf-8", newline="\n") as f:
        f.write(prompt)
    res = runner.execute(wt, "Прочитай .jc/PLAN.md и ответь строго по правилам оттуда.", model, "jc plan", timeout,
                         e=e, agent="jc-planner")
    if res.get("error") and not res.get("text"):
        raise RuntimeError(res["error"])
    return res.get("text") or ""


def ask(model: str, prompt: str, wt: str, timeout: int, e: dict | None, system: str = SYSTEM) -> str:
    if model == "codex":
        return ask_codex(system + "\n\n" + prompt, wt, timeout)
    if model.startswith("swarm/"):
        return review.ask_router(model, prompt, "any", timeout, system=system, max_tokens=16000)
    return ask_opencode(model, system + "\n\n" + prompt, wt, timeout, e)


# ---- the plan as data -------------------------------------------------------------------------------------------
def extract_json(text: str) -> tuple:
    blocks = re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", text or "", re.S)
    candidates = blocks[::-1] or []
    if not candidates and text and "{" in text and "}" in text:
        candidates = [text[text.index("{"): text.rindex("}") + 1]]
    err = "JSON-план не найден"
    for c in candidates:
        try:
            data = json.loads(c)
            if isinstance(data, dict):
                return data, ""
        except ValueError as ex:
            err = f"JSON не разобрался: {ex}"
            continue
    return None, "в ответе нет JSON-плана в блоке ```json" if not candidates else err


def validate(plan: dict, wt: str, cfg: dict, taken: set, red_check=None) -> list:
    """Everything the program can check without a model. An empty list means the plan may go on."""
    problems = []
    tasks = plan.get("tasks")
    if not isinstance(tasks, list) or not tasks:
        return ["в плане нет задач"]
    files_map = plan.get("acceptance_files") or {}
    if not isinstance(files_map, dict):
        return ["acceptance_files — не словарь путь → текст"]
    known_tests = {gates.norm(str(p)) for p in files_map}
    keys = [t.get("key") for t in tasks if isinstance(t, dict)]
    if len(keys) != len(tasks):
        return ["задачи плана должны быть объектами"]
    if len(set(keys)) != len(keys):
        problems.append("ключи задач повторяются")
    for k in keys:
        if not isinstance(k, str) or not project.KEY_RE.match(k):
            problems.append(f"ключ «{k}»: только латиница, цифры, - _ . (до 40 символов)")
        elif k in taken:
            problems.append(f"ключ {k} уже занят в проекте")
    try:
        project._toposort([t for t in tasks if isinstance(t.get("key"), str)])
    except (ValueError, KeyError) as ex:
        problems.append(f"зависимости: {ex}")
    protected = cfg.get("protected") or []
    for t in tasks:
        k = t.get("key")
        for d in t.get("depends") or []:
            if d not in keys and d not in taken:
                problems.append(f"{k}: зависит от неизвестной задачи {d}")
        if not str(t.get("goal") or "").strip():
            problems.append(f"{k}: нет цели (goal)")
        if "kind" in t and t.get("kind") not in KINDS:
            problems.append(f"{k}: kind «{t.get('kind')}» — неизвестный тип задачи, допустимо: "
                            + ", ".join(KINDS))
        files, new = t.get("files") or [], set(t.get("new_files") or [])
        if not files:
            problems.append(f"{k}: не указаны файлы (files)")
        for f in files:
            f = gates.norm(f)
            if ".." in f.split("/") or os.path.isabs(f):
                problems.append(f"{k}: путь вне проекта: {f}")
            elif gates.matches(f, protected):
                problems.append(f"{k}: защищённый файл в задаче: {f}")
            elif not os.path.exists(os.path.join(wt, *f.split("/"))) and f not in new and "*" not in f:
                problems.append(f"{k}: файла {f} нет в проекте и он не объявлен в new_files")
        accept = t.get("accept") or []
        if not accept:
            problems.append(f"{k}: нет приёмочного теста (accept)")
        for a in accept:
            if not str(a).startswith("tests/acceptance/"):
                problems.append(f"{k}: приёмочный тест вне tests/acceptance/: {a}")
            elif gates.norm(str(a)) not in known_tests:
                problems.append(f"{k}: текста теста {a} нет в acceptance_files")
        for lim, top in MAX_LIMIT.items():
            v = (t.get("limits") or {}).get(lim)
            if v is not None and (not isinstance(v, int) or v <= 0 or v > top):
                problems.append(f"{k}: предел {lim}={v} вне 1…{top}")
    used_tests = {gates.norm(str(a)) for t in tasks for a in (t.get("accept") or [])}
    for path in files_map:
        if gates.norm(str(path)) not in used_tests:
            problems.append(f"лишний приёмочный файл {path}: он не указан в accept ни одной задачи")
    for path, text in files_map.items():
        if not str(path).startswith("tests/acceptance/") or ".." in str(path):
            problems.append(f"приёмочный тест вне tests/acceptance/: {path}")
            continue
        try:
            tree = ast.parse(text or "")
        except SyntaxError as ex:
            problems.append(f"{path}: синтаксическая ошибка в тесте: {ex.msg}, строка {ex.lineno}")
            continue
        if not any(isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name.startswith("test")
                   for n in ast.walk(tree)):
            problems.append(f"{path}: в файле нет ни одной функции test_…")
    if problems:
        return problems
    return (red_check or red)(plan, wt, cfg)


def red(plan: dict, wt: str, cfg: dict) -> list:
    """Every acceptance test must fail on the current code: it is written in a scratch worktree and run there.

    Uses gates.acceptance_outcomes and analyses *the exception itself* (type and object), not
    random lines of the neighbour traceback. A plain task is valid red when it has a real
    assertion failure or a collection error that names a module of the task
    (ModuleNotFoundError / ImportError / AttributeError over files/new_files of the task).
    Fixture errors, NameErrors in the test, missing external deps, collection errors of other
    modules, setup/teardown errors and exit codes 3/4 are plan problems with the error text.
    A fully green result is rejected; neighbours (skips, other errors, test-less files) are
    never hidden behind one valid failure.
    """
    py = python_of(cfg)
    if not py:
        return []                                      # not pytest: the rule cannot be checked by the program
    problems = []
    scratch = os.path.join(os.path.dirname(wt), "_plancheck")
    repo = gitops.git(["rev-parse", "--path-format=absolute", "--git-common-dir"], wt).strip()
    repo = os.path.dirname(repo) if repo.endswith(".git") else repo
    branch = "jc/_plancheck"
    try:
        gitops.git(["worktree", "remove", "--force", scratch], repo, check=False)
        gitops.git(["worktree", "prune"], repo, check=False)
        if gitops.branch_exists(repo, branch):
            gitops.git(["branch", "-D", branch], repo)
        gitops.git(["worktree", "add", "-b", branch, scratch, gitops.head(wt)], repo)
        for path, text in (plan.get("acceptance_files") or {}).items():
            full = os.path.join(scratch, *path.split("/"))
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "w", encoding="utf-8", newline="\n") as f:
                f.write(text)
        for t in plan["tasks"]:
            accept = [gates.norm(a) for a in (t.get("accept") or [])]
            problems.extend(_task_red_problems(t, accept, scratch, cfg))
    finally:
        gitops.remove_worktree(repo, scratch)
        if gitops.branch_exists(repo, branch):
            gitops.git(["branch", "-D", branch], repo, check=False)
    return problems


def _task_module_names(t: dict, scratch: str) -> set:
    """Module names that the task may import: exact module.py / module/__init__.py paths
    of files/new_files, resolved from the project root and from existing import roots
    (directories without __init__.py), supporting nested packages. No substring matching."""
    names = set()
    for f in (t.get("files") or []) + (t.get("new_files") or []):
        p = gates.norm(f)
        if not p.endswith(".py"):
            continue
        parts = p[:-3].split("/")
        if len(parts) > 1 and parts[-1] == "__init__":
            parts = parts[:-1]                          # pkg/__init__.py names the package itself
        names.add(".".join(parts))                       # project root is an import root
        for i in range(1, len(parts)):
            if os.path.exists(os.path.join(scratch, *parts[:i], "__init__.py")):
                continue                                 # a package directory is not an import root
            names.add(".".join(parts[i:]))
    return names


_ERROR_LINE = re.compile(r"^(?:E\s+)?([A-Za-z_][\w.]*)\s*:\s*(.*)$")


def _error_module(text: str) -> str | None:
    """Module named by the exception itself (ModuleNotFoundError/ImportError/AttributeError),
    or None. Analyses the exception line, not neighbouring traceback lines."""
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    exc_type = msg = None
    for ln in lines:
        m = _ERROR_LINE.match(ln)
        if m:
            exc_type, msg = m.group(1).split(".")[-1], m.group(2)
    if exc_type is None:
        return None
    if exc_type == "ModuleNotFoundError":
        m = re.match(r"No module named '([^']+)'", msg or "")
        return m.group(1) if m else None
    if exc_type == "ImportError":
        m = re.search(r"cannot import name '[^']*' from '([^']+)'", msg or "")
        if m:
            return m.group(1)
        m = re.match(r"No module named '([^']+)'", msg or "")
        return m.group(1) if m else None
    if exc_type == "AttributeError":
        m = re.match(r"module '([^']+)' has no attribute", msg or "")
        return m.group(1) if m else None
    return None


def _is_assertion_failure(message: str) -> bool:
    m = (message or "").strip()
    return m.startswith("assert ") or m.startswith("AssertionError:")


def _task_red_problems(t: dict, accept: list, scratch: str, cfg: dict) -> list:
    key = t["key"]
    timeout = int((cfg.get("timeouts") or {}).get("red", 300) or 300)
    modules = _task_module_names(t, scratch)
    problems = []
    valid_red = False
    any_collection = False
    allow_green = bool(t.get("allow_green"))
    for a in accept:
        res = gates.acceptance_outcomes(python_of(cfg), [a], scratch, timeout)
        rc = res.get("rc")
        tests = res.get("tests") or ()
        collection_errors = res.get("collection_errors") or ()
        if allow_green:
            if rc is None:
                problems.append(f"{key}: приёмочные тесты не уложились в {timeout} с: {a}")
                continue
            if collection_errors:
                for ce in collection_errors:
                    problems.append(f"{key}: ошибка сбора приёмочного теста {a}: {ce.get('message', '')}")
                continue
            if rc != 0:
                problems.append(
                    f"{key}: allow_green требует rc=0 у приёмочного теста {a}, получен rc={rc}: "
                    f"{gates.last_lines(res.get('tail') or '', 8)}")
                continue
            if not tests:
                problems.append(f"{key}: в приёмочном тесте {a} нет ни одного теста")
                continue
            passed = [tr for tr in tests if tr.get("outcome") == "passed"]
            bad = [tr for tr in tests if tr.get("outcome") != "passed"]
            for tr in bad:
                outcome = tr.get("outcome", "")
                if outcome in ("skipped", "xfailed"):
                    problems.append(f"{key}: приёмочный тест пропущен: {a}::{tr['name']}")
                elif outcome == "error":
                    problems.append(f"{key}: приёмочный тест не выполнен (ошибка): {a}::{tr['name']}: {tr.get('message', '')}")
                elif outcome == "failed":
                    problems.append(f"{key}: приёмочный тест не пройден: {a}::{tr['name']}: {tr.get('message', '')}")
                else:
                    problems.append(f"{key}: приёмочный тест имеет недопустимый исход {outcome}: {a}::{tr['name']}")
            if not passed:
                problems.append(f"{key}: в приёмочном тесте {a} нет ни одного пройденного теста")
            continue
        if rc == 0:
            skipped = [tr for tr in tests if tr["outcome"] == "skipped"]
            for tr in skipped:
                problems.append(f"{key}: приёмочный тест пропущен: {a}::{tr['name']}")
            if not skipped:
                problems.append(f"{key}: приёмочный тест уже проходит на текущем коде — он ничего не проверяет: {a}")
            continue
        if rc == 5:
            problems.append(f"{key}: pytest не нашёл в приёмочных тестах ни одного теста: {a}")
            continue
        if rc is None:
            problems.append(f"{key}: приёмочные тесты не уложились в {timeout} с: {a}")
            continue
        if rc in (3, 4):
            problems.append(f"{key}: pytest завершился с кодом {rc} на приёмочном тесте {a}: {gates.last_lines(res.get('tail') or '', 8)}")
            continue
        any_collection = bool(collection_errors)
        for ce in collection_errors:
            mod = _error_module(ce.get("message", ""))
            if mod and mod in modules:
                valid_red = True                              # collection error naming a task module
            else:
                problems.append(f"{key}: ошибка сбора приёмочного теста {a}: {ce.get('message', '')}")
        for tr in tests:
            if tr["outcome"] == "failed":
                if _is_assertion_failure(tr.get("message", "")):
                    valid_red = True                          # a real assertion failure
                else:
                    problems.append(
                        f"{key}: приёмочный тест падает не из-за assert: {a}::{tr['name']}: {tr.get('message', '')}")
            elif tr["outcome"] == "skipped":
                problems.append(f"{key}: приёмочный тест пропущен: {a}::{tr['name']}")
            elif tr["outcome"] == "error":
                problems.append(f"{key}: приёмочный тест не выполнен (ошибка): {a}::{tr['name']}: {tr.get('message', '')}")
        if not tests and not collection_errors:
            problems.append(f"{key}: в приёмочном тесте {a} нет ни одного теста")
    if not allow_green and not valid_red and not any_collection:
        problems.append(f"{key}: приёмочные тесты не дали ни одного падения на текущем коде")
    return problems


def prompt_for(request: str, ctx: str, cfg: dict, taken: set) -> str:
    lim = cfg.get("limits") or {}
    rules = RULES.format(files=lim.get("files", 8), lines=lim.get("lines", 400),
                         protected=", ".join(cfg.get("protected") or []), taken=", ".join(sorted(taken)) or "нет")
    return f"# Просьба владельца\n{request.strip()}\n\n{rules}\n\n{ctx}\n"


def fix_prompt(base: str, answer: str, problems: list) -> str:
    return (base + "\n\n# Твой прошлый ответ не прошёл проверку программы\n"
            + "\n".join(f"- {p}" for p in problems)
            + "\n\nИсправь план и пришли его целиком заново, одним блоком ```json.\n\nПрошлый ответ:\n"
            + (answer or "")[-12000:])


def critique(request: str, plan: dict, ctx: str, model: str, wt: str, timeout: int, e, asker) -> dict:
    prompt = (f"# Просьба владельца\n{request}\n\n# План\n```json\n{json.dumps(plan, ensure_ascii=False, indent=1)}\n```"
              f"\n\n# Проект (сокращённо)\n{ctx[:6000]}\n\n# Как проверять\n{CRITIC_GUIDE}\n\n# Формат ответа\n{review.FORMAT}")
    text = asker(model, prompt, wt, timeout, e, review.SYSTEM)
    return {**review.parse(text), "model": model, "text": text[-3000:]}


def plans_dir(name: str) -> str:
    return os.path.join(conf.PROFILE, "plans", name)


def summary_md(draft: dict) -> str:
    plan = draft["plan"]
    lines = [f"План для «{draft['request'][:200]}»", f"Составил: {draft['planner']}"
             + (f"; критик {draft['critic']['model']}: {draft['critic']['verdict']}" if draft.get("critic") else "")
             + (f"; мозг задач: {', '.join(draft['brain'])}" if draft.get("brain") else ""),
             "", plan.get("summary", "").strip(), ""]
    for t in plan["tasks"]:
        extra = []
        if t.get("depends"):
            extra.append("после " + ", ".join(t["depends"]))
        if t.get("critical"):
            extra.append("критичная")
        if t.get("allow_green"):
            extra.append("без красной проверки")
        if t.get("limits"):
            extra.append("пределы " + json.dumps(t["limits"]))
        lines.append(f"- {t['key']}: {t.get('title', '')} — файлы {', '.join(t.get('files') or [])}"
                     + (f" ({'; '.join(extra)})" if extra else ""))
    for label, key in (("Вопросы", "questions"), ("Допущения", "assumptions")):
        if plan.get(key):
            lines += ["", label + ":"] + [f"- {q}" for q in plan[key]]
    if (draft.get("critic") or {}).get("risks"):
        lines += ["", "Риски по мнению критика:"] + [f"- {r}" for r in draft["critic"]["risks"]]
    if not draft.get("critic"):
        lines += ["", "Критик не ответил: план прошёл только проверку программой."]
    return "\n".join(lines)


def make(con, prow, request: str, cfg: dict, asker=None, red_check=None, log=print, brain=None) -> dict:
    """A draft plan for the request; raises PlanError if no planner produced a valid one."""
    asker = asker or ask
    with gitops.integ_lock(prow["name"]):                 # not while a run merges into it
        integ = gitops.ensure_integration(prow["path"], prow["base"], prow["integration"],
                                          project.wt_root(prow["name"]))
        gitops.sync_with_base(integ, prow["base"])
    ctx = context.build(con, prow, request, cfg, integ)
    taken = {r["key"] for r in db.tasks(con, prow["id"])}
    base_prompt = prompt_for(request, ctx, cfg, taken)
    timeout = int((cfg.get("timeouts") or {}).get("plan", 900))
    total = int((cfg.get("timeouts") or {}).get("plan_total", 1800))   # the whole planning, all models and rounds
    deadline = time.monotonic() + total
    e = runner.env() if asker is ask else None
    history = []
    log(f"контекст собран: {len(ctx)} знаков; планировщики: {', '.join(cfg.get('planners') or DEFAULT_PLANNERS)}")
    for model in cfg.get("planners") or DEFAULT_PLANNERS:
        prompt, answer = base_prompt, ""
        for round_ in range(3):
            left = int(deadline - time.monotonic())
            if left < 60:
                history.append(f"{model}: общий предел планирования {total} с исчерпан")
                log(f"общий предел планирования {total} с исчерпан")
                break
            log(f"планировщик {model}, круг {round_ + 1} (осталось {left} с)")
            try:
                answer = asker(model, prompt, integ, min(timeout, left), e, SYSTEM)
            except (OSError, RuntimeError, ValueError) as ex:
                history.append(f"{model}: {str(ex)[:300]}")
                log(f"планировщик {model} не ответил: {str(ex)[:200]}")
                break
            plan, err = extract_json(answer)
            log(f"проверка плана программой ({len((plan or {}).get('tasks') or [])} задач)")
            problems = [err] if err else validate(plan, integ, cfg, taken, red_check)
            history.append(f"{model}, круг {round_ + 1}: " + ("; ".join(problems) if problems else "план прошёл проверку"))
            if not problems:
                log("план прошёл проверку")
                break
            log(f"план {model} не прошёл проверку: " + "; ".join(problems)[:300])
            prompt = fix_prompt(base_prompt, answer, problems)
        else:
            continue
        if not answer or problems:
            continue
        critic = None
        critics = [c for c in (cfg.get("critics") or DEFAULT_CRITICS) if c != model]
        critic_cfg = cfg.get("timeouts") or {}
        for cm in critics:
            left = int(deadline - time.monotonic())
            if left < 60:
                history.append("критик: общий предел планирования исчерпан, план без критика")
                break
            # a critic gets less time than the planner: it reads a plan, not the whole project (30.11: the swarm's
            # critic took most of an hour and planning stalled); OpenCode models get their own limit
            own_timeout = int(critic_cfg.get("critic_opencode", 600) if cm.startswith("opencode/")
                              else critic_cfg.get("critic", 300))
            critic_timeout = min(own_timeout, left)
            log(f"критик {cm} (до {critic_timeout} с)")
            try:
                critic = critique(request, plan, ctx, cm, integ, critic_timeout, e, asker)
            except (OSError, RuntimeError, ValueError) as ex:
                history.append(f"критик {cm}: {str(ex)[:200]}")
                log(f"критик {cm} не ответил: {str(ex)[:150]}")
                continue
            if critic["verdict"]:
                break
            critic = None
        if critic and critic["verdict"] == "fix":
            log(f"критик {critic['model']}: исправить — " + "; ".join(critic["fixes"])[:300])
            fix = (base_prompt + "\n\n# Критик нашёл в твоём плане\n" + "\n".join(f"- {x}" for x in critic["fixes"])
                   + "\n\nУчти это и пришли план целиком заново, одним блоком ```json.\n\nПрошлый план:\n```json\n"
                   + json.dumps(plan, ensure_ascii=False)[:30000] + "\n```")
            try:
                revised, err = extract_json(asker(model, fix, integ, timeout, e, SYSTEM))
                rp = [err] if err else validate(revised, integ, cfg, taken, red_check)
            except (OSError, RuntimeError, ValueError) as ex:
                revised, rp = None, [str(ex)[:200]]
            history.append("после критика: " + ("; ".join(rp) if rp else "исправленный план прошёл проверку"))
            if not rp:
                plan = revised
        draft = {"id": dt.datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4],
                 "created": conf.now(), "request": request, "planner": model, "plan": plan,
                 "critic": critic and {k: critic[k] for k in ("model", "verdict", "fixes", "risks")},
                 "history": history, "status": "draft", "brain": conf.resolve_models(brain or [])}
        os.makedirs(plans_dir(prow["name"]), exist_ok=True)
        with open(os.path.join(plans_dir(prow["name"]), draft["id"] + ".json"), "w", encoding="utf-8") as f:
            json.dump(draft, f, ensure_ascii=False, indent=1)
        db.event(con, "plan", prow["id"], id=draft["id"], planner=model, tasks=len(plan["tasks"]),
                 critic=draft["critic"] and draft["critic"]["verdict"])
        return draft
    raise PlanError("ни один планировщик не дал годного плана:\n" + "\n".join(history[-8:]))


def drafts(name: str) -> list:
    d = plans_dir(name)
    out = []
    for fn in sorted(os.listdir(d)) if os.path.isdir(d) else []:
        if fn.endswith(".json"):
            with open(os.path.join(d, fn), encoding="utf-8") as f:
                out.append(json.load(f))
    return out


def approve(con, prow, draft_id: str | None = None) -> dict:
    pending = [x for x in drafts(prow["name"]) if x["status"] == "draft"]
    if draft_id:
        pending = [x for x in pending if x["id"] == draft_id]
    if not pending:
        raise ValueError("нет черновика плана для утверждения")
    draft = pending[-1]
    tasks = draft["plan"]["tasks"]
    if draft.get("brain"):                          # the owner's brain for this request, unless a task names its own
        tasks = [dict(t, models=t.get("models") or draft["brain"]) for t in tasks]
    project.import_plan(con, prow, {"acceptance_files": draft["plan"].get("acceptance_files") or {}, "tasks": tasks})
    draft["status"], draft["approved"] = "approved", conf.now()
    with open(os.path.join(plans_dir(prow["name"]), draft["id"] + ".json"), "w", encoding="utf-8") as f:
        json.dump(draft, f, ensure_ascii=False, indent=1)
    db.event(con, "plan_approved", prow["id"], id=draft["id"])
    return draft


# ---- re-planning a stuck task -----------------------------------------------------------------------------------
SPLIT = """# Задача не далась исполнителям
Ключ: {key}. Цель: {goal}
Файлы задачи: {files}
Файлы каждой части должны соответствовать files исходной задачи, с учётом её шаблонов.
Её приёмочные тесты (они остаются и должны пройти в конце): {accept}
{tests}

Что не вышло в последних попытках:
{failures}

Разбей эту задачу на 2–4 задачи поменьше. Ключи — "{key}-1", "{key}-2", … Последняя задача получает ровно
"accept": {accept_json} (эти файлы уже есть, в acceptance_files их не присылай); остальным — свои новые приёмочные
тесты. Последняя зависит от предыдущих. Остальные правила — ниже."""


def origin_goal(con, prow, task: dict) -> str:
    """The goal the whole endeavour started from — what a part of a split task must keep in mind.

    The task's own `parent_goal` if it has one (that is what a split writes into every part). Otherwise — a task
    recorded before this column existed has only a `parent` — the goal of the oldest ancestor found along the
    `parent` chain inside the project; a root task keeps its own goal, word for word (spaces and newlines
    included): the narrow goal of a middle part is not the owner's goal.
    """
    rows = {r["key"]: r for r in db.tasks(con, prow["id"])}
    key, deepest, seen = task.get("key") or "", "", set()
    while key and key in rows and key not in seen:
        seen.add(key)
        row = rows[key]
        common = str(row["parent_goal"] or "")
        if common:
            return common
        deepest = str(row["goal"] or "")
        key = str(row["parent"] or "")
    return deepest


def split(con, prow, task: dict, cfg: dict, asker=None, red_check=None, log=print) -> list:
    """Replace a stuck task with smaller ones; returns the new keys or raises PlanError."""
    asker = asker or ask
    with gitops.integ_lock(prow["name"]):
        integ = gitops.ensure_integration(prow["path"], prow["base"], prow["integration"],
                                          project.wt_root(prow["name"]))
        try:
            gitops.sync_with_base(integ, prow["base"])      # the check looks at the code the owner has now
        except gitops.GitError as ex:
            if gitops.is_repo(integ):                       # a real conflict still stops everything untouched
                raise
            log(f"git недоступен, ветку интеграции не обновил: {str(ex)[:200]}")
    tests = []
    for a in task["accept"]:
        tests.append(f"--- {a}\n" + context.read(os.path.join(integ, *a.split("/")), 8000))
    common_goal = origin_goal(con, prow, task)              # the goal the parts must keep, not the model's words
    fails = [a for a in db.finished_attempts(con, task["id"]) if a["feedback"]][-2:]
    failures = "\n\n".join(f"Попытка {a['n']} ({a['model']}):\n{a['feedback'][:2500]}" for a in fails) or "нет записей"
    taken = {r["key"] for r in db.tasks(con, prow["id"])}
    request = SPLIT.format(key=task["key"], goal=task["goal"], files=", ".join(task["files"]),
                           accept=", ".join(task["accept"]), accept_json=json.dumps(task["accept"]),
                           tests="\n".join(tests), failures=failures)
    ctx = context.build(con, prow, task["goal"] + " " + " ".join(task["files"]), cfg, integ, budget=40_000)
    base_prompt = prompt_for(request, ctx, cfg, taken)
    timeout = int((cfg.get("timeouts") or {}).get("plan", 900))
    e = runner.env() if asker is ask else None

    # Действующие пределы родителя: проектные, поверх них — пределы родителя;
    # для отсутствующих проектных значений — обычные пределы 8 файлов / 400 строк.
    _proj_limits = cfg.get("limits") or {}
    parent_limits = {"files": _proj_limits.get("files", 8), "lines": _proj_limits.get("lines", 400)}
    own_limits = task.get("limits")
    if isinstance(own_limits, str):                       # a row read before its columns were decoded
        own_limits = db.loads(own_limits, {})
    if not isinstance(own_limits, dict):
        own_limits = {}
    for _k in ("files", "lines"):
        if own_limits.get(_k) is not None:
            parent_limits[_k] = own_limits[_k]

    # Тип задачи для частей: явно заданный допустимый тип части сохраняется, остальные наследуют тип родителя,
    # а у старой задачи без kind (пусто или мусор в старом журнале) — общий default feature.
    parent_kind = task.get("kind")
    if not isinstance(parent_kind, str) or parent_kind not in KINDS:
        parent_kind = "feature"

    def check(plan: dict) -> list:
        given = dict(plan.get("acceptance_files") or {})
        for a in task["accept"]:                      # the original tests already exist: let validate see them
            given.setdefault(a, context.read(os.path.join(integ, *a.split("/")), 200_000) or "def test_placeholder():\n    pass\n")
        problems = validate({**plan, "acceptance_files": given}, integ, cfg, taken,
                            red_check or (lambda p, w, c: red({**p, "tasks": [t for t in p["tasks"]
                                                                               if t.get("accept") != task["accept"]]}, w, c)))
        tasks = plan.get("tasks") or []
        # рамка файлов родителя: каждый files и new_files подзадачи должен соответствовать files родителя
        parent_files = task.get("files") or []
        for t in tasks:
            k = t.get("key")
            for path in (t.get("files") or []) + (t.get("new_files") or []):
                if not gates.matches(path, parent_files):
                    problems.append(f"{k}: файл {gates.norm(path)} вне рамки исходной задачи")
            child_limits = t.get("limits") or {}
            if isinstance(child_limits, dict):
                for lim in ("files", "lines"):
                    v = child_limits.get(lim)
                    if v is not None and isinstance(v, int) and not isinstance(v, bool):
                        if v > parent_limits[lim]:
                            problems.append(f"{k}: предел {lim}={v} превышает допустимый {parent_limits[lim]}")
        if tasks and sorted(tasks[-1].get("accept") or []) != sorted(task["accept"]):
            problems.append("последняя задача должна получить ровно исходные приёмочные тесты")
        if not 2 <= len(tasks) <= 4:
            problems.append("нужно 2–4 задачи")
        if any(not str(t.get("key", "")).startswith(task["key"] + "-") for t in tasks):
            problems.append(f"ключи задач должны начинаться с {task['key']}-")
        return problems

    for model in cfg.get("planners") or DEFAULT_PLANNERS:
        prompt = base_prompt
        for _ in range(2):
            try:
                answer = asker(model, prompt, integ, timeout, e, SYSTEM)
            except (OSError, RuntimeError, ValueError) as ex:
                log(f"перепланирование: {model} не ответил: {str(ex)[:200]}")
                break
            plan, err = extract_json(answer)
            problems = [err] if err else check(plan)
            if not problems:
                for t in plan["tasks"]:
                    t["parent"] = task["key"]
                    t["parent_goal"] = common_goal            # what a model sent here is not trusted
                    t.setdefault("critical", bool(task.get("critical")))
                    if "kind" not in t:                       # a part without its own type inherits the parent's
                        t["kind"] = parent_kind
                    # наследование пропущенных пределов от действующего предела родителя (по размерности)
                    child = t.get("limits") or {}
                    if not isinstance(child, dict):
                        child = {}
                    t["limits"] = {**parent_limits, **child}
                own = {k: v for k, v in (plan.get("acceptance_files") or {}).items() if k not in task["accept"]}
                project.import_plan(con, prow, {"acceptance_files": own, "tasks": plan["tasks"]})
                keys = [t["key"] for t in plan["tasks"]]
                last = keys[-1]
                for r in db.tasks(con, prow["id"]):          # dependents now wait for the last subtask
                    deps = db.loads(r["depends"], []) or []
                    if task["key"] in deps:
                        con.execute("update task set depends=? where id=?",
                                    (json.dumps([last if d == task["key"] else d for d in deps]), r["id"]))
                con.execute("update task set replans=replans+1 where id=?", (task["id"],))
                db.set_state(con, task["id"], "cancelled", "разбита на " + ", ".join(keys))
                db.event(con, "split", prow["id"], task["id"], into=keys, planner=model)
                log(f"{task['key']}: разбита на {', '.join(keys)} ({model})")
                return keys
            log(f"перепланирование {model}: " + "; ".join(problems)[:300])
            prompt = fix_prompt(base_prompt, answer, problems)
    raise PlanError(f"задачу {task['key']} не удалось разбить")
