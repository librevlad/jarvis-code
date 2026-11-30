"""The planner's context, gathered without a model: a compact picture instead of the whole repository.

What a strong model needs to plan well, within a fixed budget of characters: the project's rules (README, AGENTS,
CLAUDE), a map of the code (files, classes and functions with lines), the files most related to the request in
full, the existing tests, recent commits, the project's open tasks and — when the project names its folder in the
owner's JARVIS memory — the latest handoff, decisions and state notes. Relevance is plain word overlap: the request's
words (Russian stems by their first letters) against paths, symbols and file text.
"""
from __future__ import annotations

import ast
import os
import re

from . import db, gitops

VAULT = os.path.join(os.path.expanduser("~"), "Documents", "JARVIS")
TEXT_EXT = {".py", ".md", ".txt", ".json", ".toml", ".ini", ".cfg", ".ps1", ".sh", ".js", ".ts", ".yml", ".yaml",
            ".html", ".css", ".sql", ".cmd", ".bat"}
STOP = {"сделай", "надо", "нужно", "чтобы", "чтоб", "добавь", "добавить", "сделать", "пусть", "который", "которая",
        "the", "and", "for", "with", "that", "this", "from", "into", "add", "make", "please", "когда", "если", "также"}


def words(text: str) -> set:
    out = set()
    for w in re.findall(r"[A-Za-zА-Яа-яЁё_][A-Za-zА-Яа-яЁё0-9_]{2,}", text or ""):
        w = w.lower()
        if w in STOP:
            continue
        out.add(w[:5] if re.match(r"[а-яё]", w) and len(w) > 5 else w)
        for part in re.split(r"[_]", w):                   # snake_case parts of identifiers
            if len(part) >= 3 and part != w:
                out.add(part)
    return out


def tracked(wt: str) -> list:
    return [p for p in gitops.git(["ls-files"], wt).splitlines() if p.strip()]


def symbols(path: str) -> list:
    """Top-level classes and functions with their first docstring line; methods of classes one level deep."""
    try:
        with open(path, encoding="utf-8") as f:
            tree = ast.parse(f.read())
    except (OSError, SyntaxError, ValueError):
        return []
    out = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            doc = (ast.get_docstring(node) or "").strip().splitlines()
            kind = "class" if isinstance(node, ast.ClassDef) else "def"
            out.append((node.lineno, f"{kind} {node.name}", doc[0][:100] if doc else ""))
            if isinstance(node, ast.ClassDef):
                for sub in node.body:
                    if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)) and not sub.name.startswith("__"):
                        out.append((sub.lineno, f"  def {node.name}.{sub.name}", ""))
        elif isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name) \
                and node.targets[0].id.isupper():
            out.append((node.lineno, f"{node.targets[0].id} =", ""))
    return out


def read(path: str, limit: int) -> str:
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read(limit + 1)
    except (OSError, UnicodeDecodeError):
        return ""
    return text if len(text) <= limit else text[:limit] + "\n… (обрезано)"


def score_files(wt: str, files: list, keys: set) -> list:
    scored = []
    for rel in files:
        ext = os.path.splitext(rel)[1].lower()
        if ext not in TEXT_EXT:
            continue
        full = os.path.join(wt, *rel.split("/"))
        try:
            if os.path.getsize(full) > 300_000:
                continue
        except OSError:
            continue
        s = 0
        low_path = rel.lower()
        s += 6 * sum(1 for k in keys if k in low_path)
        body = read(full, 200_000).lower()
        if body:
            s += sum(min(body.count(k), 8) for k in keys)
        if ext == ".py":
            s += 3 * sum(1 for _, name, _ in symbols(full) for k in keys if k in name.lower())
        if s:
            scored.append((s, rel))
    scored.sort(key=lambda x: (-x[0], x[1]))
    return scored


def memory_notes(folder: str, keys: set, limit: int) -> str:
    """The project's own notes in JARVIS memory; personal folders («Жизнь») are never read."""
    if not folder or folder.split("/")[0] == "Жизнь":
        return ""
    base = os.path.join(VAULT, *folder.split("/"))
    if not os.path.isdir(base):
        return ""
    parts = []
    for name, how, size in (("HANDOFF.md", "tail", limit // 2), ("Решения.md", "tail", limit // 4),
                            ("Состояние.md", "head", limit // 4)):
        text = read(os.path.join(base, name), 400_000)
        if not text:
            continue
        text = text[-size:] if how == "tail" else text[:size]
        parts.append(f"### {folder}/{name} ({'конец' if how == 'tail' else 'начало'})\n{text.strip()}")
    return "\n\n".join(parts)


def build(con, prow, request: str, cfg: dict, wt: str, budget: int = 80_000) -> str:
    keys = words(request)
    files = tracked(wt)
    out = [f"# Контекст проекта {prow['name']}", "",
           f"Основная ветка: {prow['base']}. Команда тестов: `{cfg.get('test')}`.",
           f"Защищённые файлы (их задачи не меняют): {', '.join(cfg.get('protected') or [])}.",
           f"Обычный предел задачи: {cfg.get('limits', {}).get('files')} файлов, {cfg.get('limits', {}).get('lines')} строк.", ""]
    for name, lim in (("README.md", 4000), ("AGENTS.md", 3000), ("CLAUDE.md", 3000)):
        text = read(os.path.join(wt, name), lim)
        if text:
            out += [f"## {name}", text.strip(), ""]
    # the map: every Python file with its symbols, most relevant first; other files by name
    scored = score_files(wt, files, keys)
    rank = {rel: i for i, (_, rel) in enumerate(scored)}
    py = sorted([f for f in files if f.endswith(".py")], key=lambda f: (rank.get(f, 10 ** 6), f))
    map_lines = []
    for rel in py:
        syms = symbols(os.path.join(wt, *rel.split("/")))
        map_lines.append(f"- {rel}" + ("" if syms else " (без функций верхнего уровня)"))
        for line, name, doc in syms[:40]:
            map_lines.append(f"    {line}: {name}" + (f" — {doc}" if doc else ""))
    others = [f for f in files if not f.endswith(".py")]
    out += ["## Карта кода (сначала связанное с запросом)", *map_lines[:600]]
    if others:
        out += ["", "Прочие файлы: " + ", ".join(others[:200]) + (" …" if len(others) > 200 else "")]
    tests = [f for f in py if re.search(r"(^|/)tests?/|(^|/)test_[^/]*\.py$", f)]
    if tests:
        out += ["", "## Тесты", *[f"- {t}" for t in tests[:80]]]
    log = gitops.git(["log", "-15", "--format=%h %s"], wt, check=False).strip()
    if log:
        out += ["", "## Последние коммиты", log]
    open_tasks = [r for r in db.tasks(con, prow["id"]) if r["state"] not in ("accepted", "cancelled")]
    if open_tasks:
        out += ["", "## Открытые задачи JARVIS Code в этом проекте"]
        out += [f"- {r['key']} ({r['state']}): {r['title']}" for r in open_tasks[:30]]
    head = "\n".join(out)
    mem = memory_notes(cfg.get("memory") or "", keys, 12_000)
    if mem:
        head += "\n\n## Память JARVIS по проекту\n" + mem
    # the most related files in full, while the budget lasts
    body, used = [], len(head)
    for s, rel in scored[:12]:
        if used > budget - 2000:
            break
        text = read(os.path.join(wt, *rel.split("/")), min(20_000, budget - used - 500))
        if not text:
            continue
        block = f"\n\n## Файл {rel} (связь с запросом: {s})\n```\n{text}\n```"
        body.append(block)
        used += len(block)
    return (head + "".join(body))[:budget]
