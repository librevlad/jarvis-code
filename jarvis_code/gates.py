"""The gates (RFC §8): cheap checks first, all run by the program itself; a model never says "done".

В0 — the frame of the change (files of the task only, protected files untouched, size, no keys, no new
dependencies, the owner's checkout untouched); В1 — build commands; В2 — the acceptance tests and every old test.
"""
from __future__ import annotations

import fnmatch
import os
import re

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
    return problems, last_lines(out) if rc != 0 else last_lines(out, 5)


def last_lines(text: str, n: int = 40) -> str:
    lines = [l for l in (text or "").splitlines() if l.strip()]
    return "\n".join(lines[-n:])[-4000:]


def signature(problems: list, tail: str) -> str:
    """What failed, without the noise: the same signature twice means the executor is stuck (RFC §9)."""
    kinds = sorted({p.split(":")[0] for p in problems})
    failed = sorted(set(re.findall(r"^(?:FAILED|ERROR) (\S+)", tail or "", re.M)))[:5]
    return "|".join(kinds + failed)
