"""The gates (RFC §8): cheap checks first, all run by the program itself; a model never says "done".

В0 — the frame of the change (files of the task only, protected files untouched, size, no keys, no new
dependencies, the owner's checkout untouched); В1 — build commands; В2 — the acceptance tests and every old test.
"""
from __future__ import annotations

import ast
import fnmatch
import os
import re
import uuid
import xml.etree.ElementTree as ET

from . import conf, procs

SECRET_RES = [
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"\b(sk|rk)-[A-Za-z0-9_-]{20,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{30,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{35}\b"),                       # Telegram bot token
    re.compile(r"(?i)(api[_-]?key|secret|token|passw(or)?d)\s*[:=]\s*['\"][^'\"\s]{16,}['\"]"),
]
DEP_FILES = {"pyproject.toml", "setup.py", "setup.cfg", "Pipfile", "Pipfile.lock", "poetry.lock", "package.json",
             "package-lock.json", "pnpm-lock.yaml", "yarn.lock", "Cargo.toml", "Cargo.lock", "go.mod", "go.sum"}


def norm(path: str) -> str:
    p = path.replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p


def matches(path: str, patterns) -> bool:
    path = norm(path)
    for p in patterns or ():
        p = norm(p)
        if fnmatch.fnmatchcase(path, p):
            return True
        if p.endswith("/**") and (path == p[:-3] or path.startswith(p[:-3] + "/")):
            return True
    return False


def is_dep_file(path: str) -> bool:
    name = os.path.basename(norm(path))
    return name in DEP_FILES or fnmatch.fnmatchcase(name, "requirements*.txt")


def journal_lines(text: str) -> list:
    """Lines with their endings kept, so that a missing final newline or CRLF -> LF counts as a rewrite."""
    parts = text.split("\n")
    return [p + "\n" for p in parts[:-1]] + ([parts[-1]] if parts[-1] else [])


def journal_appended(base: str, head: str) -> bool:
    """The old lines must be exactly the first lines of the new version: no loss, edit, move or middle insert."""
    before = journal_lines(base)
    return journal_lines(head)[:len(before)] == before


# Static check of module patching: only the text of the change is read, never the code itself.
_SKIPPED_BODIES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)
_ASSIGN_STMTS = (ast.Assign, ast.AnnAssign, ast.AugAssign)
_COMPS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)


def _line(node) -> int:
    return int(getattr(node, "lineno", 0) or 0)


def _ast_children(node):
    """Children in source order, without function/class/lambda bodies."""
    for field, value in ast.iter_fields(node):
        if field == "body" and isinstance(node, _SKIPPED_BODIES):
            continue
        if isinstance(value, list):
            for item in value:
                if isinstance(item, ast.AST):
                    yield item
        elif isinstance(value, ast.AST):
            yield value


def _walk_ast(node):
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        stack.extend(reversed(list(_ast_children(current))))


def _root_name(node):
    while isinstance(node, (ast.Attribute, ast.Subscript)):
        node = node.value
    return node.id if isinstance(node, ast.Name) else None


def _target_parts(target):
    if isinstance(target, (ast.Tuple, ast.List)):
        for item in target.elts:
            yield from _target_parts(item)
    elif isinstance(target, ast.Starred):
        yield from _target_parts(target.value)
    else:
        yield target


def _assignment_targets(stmt):
    return list(stmt.targets) if isinstance(stmt, ast.Assign) else [stmt.target]


def _is_sys_modules(node, sys_names: set, module_names: set) -> bool:
    if isinstance(node, ast.Subscript):
        value = node.value
        if isinstance(value, ast.Name) and value.id in module_names:
            return True
        return (isinstance(value, ast.Attribute) and value.attr == "modules"
                and isinstance(value.value, ast.Name) and value.value.id in sys_names)
    return False


def _pattern_names(pattern):
    for node in _walk_ast(pattern):
        if isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name:
            yield node.name
        elif isinstance(node, ast.MatchMapping) and node.rest:
            yield node.rest


class _ImportPatchScan:
    """Collects source lines where an imported name's own attributes are replaced at module level."""

    def __init__(self):
        self.names = set()          # names bound by import / import as / from import as
        self.sys = set()            # names bound to the sys module
        self.modules = set()        # names bound to sys.modules
        self.setattr = set()        # names bound to the built-in setattr
        self.lines = set()

    def scan(self, tree) -> list:
        self.visit(tree)
        return sorted(self.lines)

    def visit(self, node) -> None:
        if node is None:
            return
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            for field, value in ast.iter_fields(node):
                if field != "body":
                    self._visit_value(value)
            self._unbind_name(node.name)
        elif isinstance(node, ast.Lambda):
            self._visit_value(node.args)                    # the lambda body is a different scope
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            self._record_import(node)
        elif isinstance(node, _ASSIGN_STMTS):
            self._visit_assign(node)
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            self._visit_value(node.iter)
            self._unbind(node.target)
            self._visit_value(node.body)
            self._visit_value(node.orelse)
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                self._visit_value(item.context_expr)
                if item.optional_vars:
                    self._unbind(item.optional_vars)
            self._visit_value(node.body)
        elif isinstance(node, ast.ExceptHandler):
            self._visit_value(node.type)
            if node.name:
                self._unbind_name(node.name)
            self._visit_value(node.body)
        elif isinstance(node, ast.NamedExpr):
            self._visit_value(node.value)
            self._unbind(node.target)
        elif isinstance(node, ast.Delete):
            for target in node.targets:
                self._visit_value(target)
                self._unbind(target)
        elif isinstance(node, _COMPS):
            self._visit_comprehension(node)
        elif hasattr(ast, "Match") and isinstance(node, ast.Match):
            self._visit_value(node.subject)
            for case in node.cases:
                self._visit_value(case.pattern)
                for name in _pattern_names(case.pattern):
                    self._unbind_name(name)
                self._visit_value(case.guard)
                self._visit_value(case.body)
        else:
            if isinstance(node, ast.Call) and self._check_call(node, self.names, self.setattr):
                self.lines.add(_line(node))
            for _, value in ast.iter_fields(node):
                self._visit_value(value)

    def _visit_value(self, value) -> None:
        if isinstance(value, (list, tuple)):
            for item in value:
                if isinstance(item, ast.AST):
                    self.visit(item)
        elif isinstance(value, ast.AST):
            self.visit(value)

    def _record_import(self, node) -> None:
        if isinstance(node, ast.Import):
            for alias in node.names:
                bound = alias.asname or alias.name.split(".")[0]
                self.names.add(bound)
                if alias.name == "sys" or alias.name.startswith("sys."):
                    self.sys.add(bound)
            return
        if node.level:                                  # a relative import is not the built-in sys module
            module = ""
        else:
            module = node.module or ""
        for alias in node.names:
            if alias.name == "*":
                if module == "sys":
                    self.modules.add("modules")
                if module == "builtins":
                    self.setattr.add("setattr")
                continue
            bound = alias.asname or alias.name
            self.names.add(bound)
            if module == "sys" and alias.name == "modules":
                self.modules.add(bound)
            if module == "builtins" and alias.name == "setattr":
                self.setattr.add(bound)

    def _unbind_name(self, name: str) -> None:
        self.names.discard(name)
        self.sys.discard(name)
        self.modules.discard(name)
        self.setattr.discard(name)

    def _unbind(self, target) -> None:
        for part in _target_parts(target):
            if isinstance(part, ast.Name):
                self._unbind_name(part.id)

    def _check_call(self, node, names: set, setattr_names: set) -> bool:
        func = node.func
        if isinstance(func, ast.Name):
            if func.id != "setattr" and func.id not in setattr_names:
                return False
        elif isinstance(func, ast.Attribute):
            if func.attr != "setattr" or _root_name(func.value) not in names:
                return False
        else:
            return False
        if not node.args:
            return False
        return _root_name(node.args[0]) in names

    def _check_target(self, target, names: set, sys_names: set, module_names: set) -> None:
        for part in _target_parts(target):
            if isinstance(part, ast.Name):
                continue
            if _is_sys_modules(part, sys_names, module_names) or (
                    isinstance(part, (ast.Attribute, ast.Subscript)) and _root_name(part) in names):
                self.lines.add(_line(part))

    def _visit_assign(self, node) -> None:
        names, sys_names, module_names = set(self.names), set(self.sys), set(self.modules)
        setattr_names = set(self.setattr)
        targets = _assignment_targets(node)
        binds = not (isinstance(node, ast.AnnAssign) and node.value is None)  # a bare annotation binds nothing
        if binds:
            for target in targets:
                self._check_target(target, names, sys_names, module_names)
        expressions = list(targets) if binds else []
        for field in ("value", "annotation"):
            value = getattr(node, field, None)
            if value is not None:
                expressions.append(value)
        for expr in expressions:
            for child in _walk_ast(expr):
                if isinstance(child, ast.Call) and self._check_call(child, names, setattr_names):
                    self.lines.add(_line(child))
                elif isinstance(child, ast.NamedExpr):
                    self._unbind(child.target)          # a walrus inside the value rebinds for later lines
        if binds:
            for target in targets:
                self._unbind(target)                    # an explicit redefinition stops being an import

    def _visit_comprehension(self, node) -> None:
        saved = (set(self.names), set(self.sys), set(self.modules), set(self.setattr))
        try:
            for gen in node.generators:
                self._visit_value(gen.iter)
                self._unbind(gen.target)
                for condition in gen.ifs:
                    self._visit_value(condition)
            if isinstance(node, ast.DictComp):
                self._visit_value(node.key)
                self._visit_value(node.value)
            else:
                self._visit_value(node.elt)
        finally:
            self.names, self.sys, self.modules, self.setattr = saved


def _import_patch_problems(ch: dict) -> list:
    """Check the full HEAD text of new and changed Python files; a file that cannot be parsed is skipped."""
    content = ch.get("content") or {}
    found = []
    for record in ch.get("files") or ():
        path = norm(record.get("path", ""))
        if not path.endswith(".py") or "tests" in path.split("/"):
            continue
        versions = content.get(record.get("path")) or content.get(path) or {}
        head = versions.get("head")
        if not isinstance(head, str):
            continue
        try:
            tree = ast.parse(head)
        except Exception:                                # broken or undecodable source: skip this file only
            continue
        for line in _ImportPatchScan().scan(tree):
            found.append(f"подмена модуля при импорте: {path}:{line}")
    return sorted(set(found))


def python_of(cfg: dict) -> str:
    m = re.match(r'\s*(".*?"|\S+)\s+-m\s+pytest', cfg.get("test") or "")
    return m.group(1) if m else ""


def g0(task: dict, cfg: dict, ch: dict, owner_before: str, owner_after: str) -> list:
    problems = []
    if not ch["files"]:
        problems.append("изменений нет: исполнитель ничего не сделал")
    allowed = task.get("files") or []
    protected = list(cfg.get("protected") or []) + list(task.get("accept") or [])
    journals = cfg.get("append_only", conf.DEFAULT_APPEND_ONLY)
    content = ch.get("content") or {}
    for f in ch["files"]:
        p = f["path"]
        if matches(p, protected):
            problems.append(f"тронут защищённый файл: {p}")
        elif allowed and not matches(p, allowed):
            problems.append(f"файл вне задачи: {p}")
        if is_dep_file(p) and not task.get("allow_deps"):
            problems.append(f"новые зависимости без разрешения задачи: {p}")
        if matches(p, journals):
            versions = content.get(p) or {}
            base, head = versions.get("base"), versions.get("head")
            if base is not None and (head is None or not journal_appended(base, head)):
                problems.append(f"журнал переписан задним числом: {p}")
    limits = cfg.get("limits") or {}
    if len(ch["files"]) > int(limits.get("files", 8)):
        problems.append(f"слишком много файлов: {len(ch['files'])} при пределе {limits.get('files')}")
    if ch["lines"] > int(limits.get("lines", 400)):
        problems.append(f"слишком большое изменение: {ch['lines']} строк при пределе {limits.get('lines')}")
    for path, lines in ch["added"].items():
        for line in lines:
            if any(r.search(line) for r in SECRET_RES):
                problems.append(f"похоже на ключ или пароль в {path}")
                break
    if cfg.get("guard_owner_checkout", True) and owner_before != owner_after:
        problems.append("изменена папка проекта владельца, а не своя копия кода")
    problems.extend(_import_patch_problems(ch))
    return problems


def g1(cfg: dict, wt: str, env: dict | None = None) -> tuple:
    problems, tail = [], ""
    timeout = int((cfg.get("timeouts") or {}).get("build", 600))
    for cmd in cfg.get("build") or []:
        rc, out = procs.run(cmd, cwd=wt, timeout=timeout, env=env, shell=True)
        if rc != 0:
            tail = last_lines(out)
            problems.append(f"сборка не прошла ({'тайм-аут' if rc is None else f'код {rc}'}): {cmd}")
            break
    return problems, tail


def test_command(cmd: str, pending: list) -> str:
    """Acceptance tests of tasks not done yet are written in advance (RFC П2) and fail until their task is done:
    they are left out of this run. pytest gets --ignore; any other runner reads JC_PENDING_TESTS."""
    if pending and "pytest" in cmd:
        cmd += "".join(f' --ignore="{p}"' for p in pending)
    return cmd


def g2(task: dict, cfg: dict, wt: str, env: dict | None = None, pending: list | None = None) -> tuple:
    problems = []
    for f in task.get("accept") or []:
        if not os.path.exists(os.path.join(wt, f)):
            problems.append(f"нет приёмочного теста {f}")
    cmd = cfg.get("test")
    if not cmd:
        return problems + ["в проекте не задана команда тестов"], ""
    pending = [p for p in (pending or []) if os.path.exists(os.path.join(wt, p))]
    env = dict(env or os.environ)
    env["JC_PENDING_TESTS"] = os.pathsep.join(pending)
    cmd = test_command(cmd, pending)
    rc, out = procs.run(cmd, cwd=wt, timeout=int((cfg.get("timeouts") or {}).get("test", 900)), env=env, shell=True)
    if rc != 0:
        problems.append("тесты не прошли" if rc is not None else "тесты не уложились во время")
    # Приёмочные файлы проверяются отдельно только для явно заданного Python: отдельный
    # прогон pytest на каждый файл, без --ignore и прочих фильтров общей команды.
    # Голую команду pytest не подменяем другим интерпретатором.
    py = python_of(cfg) if "pytest" in cmd else ""
    if py:
        timeout = int((cfg.get("timeouts") or {}).get("test", 900))
        if isinstance(py, str) and len(py) >= 2 and py[0] == py[-1] and py[0] in "\"'":
            py = py[1:-1]
        for f in task.get("accept") or []:
            path = os.path.join(wt, f)
            if not os.path.exists(path):
                continue
            res = acceptance_outcomes(py, [f], wt, timeout, env=env)
            if res["collection_errors"]:
                for ce in res["collection_errors"]:
                    problems.append(f"ошибка сбора приёмочного теста {f}: {ce['message']}")
                continue
            tests = res["tests"]
            if not tests:
                problems.append(f"приёмочный тест не дал тестов: {f}")
                continue
            for t in tests:
                if t["outcome"] == "passed":
                    continue
                if t["outcome"] == "skipped":
                    problems.append(f"приёмочный тест не выполнен (пропущен): {f}::{t['name']}")
                elif t["outcome"] == "error":
                    problems.append(f"приёмочный тест не пройден (ошибка): {f}::{t['name']}: {t['message']}")
                else:
                    problems.append(f"приёмочный тест не пройден: {f}::{t['name']}: {t['message']}")
    return problems, last_lines(out) if rc != 0 else last_lines(out, 5)


def acceptance_outcomes(python: str, files: list, cwd: str, timeout: int, env: dict | None = None) -> dict:
    """Запускает <python> -m pytest <files> -q -p no:cacheprovider --junitxml=<cwd>/.jc/<уникальный>.xml
    и разбирает отчёт стандартной библиотекой.

    Пути и интерпретатор передаются безопасно (списком аргументов, без оболочки), поэтому пробелы в них
    не ломают запуск. Команда собирается самостоятельно: не наследует --ignore и фильтры общей команды.
    Разбирает вложенность testsuites/testcase, параметризованные тесты, методы классов, ошибки
    setup/teardown и ошибки сбора отдельно. Файл определяется из атрибута file (xunit1) или, если его
    нет (стандартный xunit2), из classname/имени модуля относительно списка файлов.
    Отсутствующий, повреждённый или неполный отчёт не считается успехом. Отчёт удаляется в finally,
    включая тайм-аут и ошибку разбора.

    Возвращает {'tests': [...], 'rc': int|None, 'tail': str, 'collection_errors': [...]}
    где у теста name, outcome (passed/failed/skipped/error), file, message.
    """
    cwd_abs = os.path.abspath(cwd)
    jc_dir = os.path.join(cwd_abs, ".jc")
    os.makedirs(jc_dir, exist_ok=True)
    report = os.path.join(jc_dir, "acceptance-" + uuid.uuid4().hex + ".xml")

    interpreter = python
    if isinstance(interpreter, str) and len(interpreter) >= 2 and interpreter[0] == interpreter[-1] and interpreter[0] in "\"'":
        interpreter = interpreter[1:-1]
    argv = [interpreter, "-m", "pytest"] + [norm(f) for f in files] + [
        "-q", "-p", "no:cacheprovider", "--junitxml=" + report,
    ]
    run_env = dict(env or os.environ)
    rc, out = procs.run(argv, cwd=cwd_abs, timeout=timeout, env=run_env)

    tests = []
    collection_errors = []
    try:
        root = ET.parse(report).getroot()
    except (OSError, ET.ParseError, ValueError):
        # отсутствующий/повреждённый/неполный отчёт — не успех
        return {"tests": [], "rc": rc, "tail": out, "collection_errors": []}
    finally:
        try:
            os.remove(report)
        except OSError:
            pass

    modules = {}
    for f in files:
        m = norm(f)
        if m.endswith(".py"):
            modules[m[:-3].replace("/", ".").replace("\\", ".")] = f

    def file_for(case):
        file_attr = case.get("file")
        if file_attr:
            return norm(file_attr)
        key = case.get("classname") or case.get("name") or ""
        for module, f in modules.items():
            if key == module or key.startswith(module + "."):
                return f
        if key:
            return key.replace(".", "/") + ".py"
        return ""

    def message_of(child):
        if child is None:
            return ""
        return (child.get("message") or "") or (child.text or "").strip()

    for case in root.iter("testcase"):
        name = case.get("name") or ""
        fail = case.find("failure")
        err = case.find("error")
        skip = case.find("skipped")
        if err is not None and (err.get("message") or "").strip() == "collection failure":
            collection_errors.append({"file": file_for(case), "message": (err.text or "").strip() or message_of(err)})
            continue
        if fail is not None:
            outcome = "failed"
        elif err is not None:
            outcome = "error"
        elif skip is not None:
            outcome = "skipped"
        else:
            outcome = "passed"
        child = fail if fail is not None else (err if err is not None else skip)
        tests.append({
            "name": name,
            "outcome": outcome,
            "file": file_for(case),
            "message": message_of(child),
        })
    return {"tests": tests, "rc": rc, "tail": out, "collection_errors": collection_errors}


def last_lines(text: str, n: int = 40) -> str:
    lines = [l for l in (text or "").splitlines() if l.strip()]
    return "\n".join(lines[-n:])[-4000:]


def signature(problems: list, tail: str) -> str:
    """What failed, without the noise: the same signature twice means the executor is stuck (RFC §9)."""
    kinds = sorted({p.split(":")[0] for p in problems})
    failed = sorted(set(re.findall(r"^(?:FAILED|ERROR) (\S+)", tail or "", re.M)))[:5]
    return "|".join(kinds + failed)
