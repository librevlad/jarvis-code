"""В3 — the second opinion (RFC §8; owner, 30.11.2026: "предусмотри code review для второго мнения").

After the program's own gates passed, a model from another provider reads the task, the acceptance tests and the
diff, and answers in a strict format. "исправить" sends the task back with the list, which goes into the next
attempt's packet. The reviewer looks for what tests cannot see: the goal not reached in general, code fitted to the
known test inputs, dangerous code, rules of the task broken. Style is not a reason to refuse.

A reviewer is reached either through the swarm router's API (models "swarm/<capability>": no OpenCode overhead) or
through OpenCode with the read-only agent `jc-reviewer` (Zen models answer only inside OpenCode), or through
Codex in its read-only sandbox (the last reserve reviewer).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import urllib.error
import urllib.request
import uuid

from . import conf, gitops, procs, runner

ROUTER = "http://127.0.0.1:18200/v1/chat/completions"
MAX_DIFF = 40000
MAX_FILE = 12000

SYSTEM = ("Ты — проверяющий кода JARVIS Code, второе мнение после автоматических тестов. Ты ничего не меняешь. "
          "Отвечай по-русски и строго в заданном формате.")

FORMAT = """ВЕРДИКТ: принять | исправить
ИСПРАВИТЬ:
1) <файл:строка> — <что не так> — <как исправить>
(или одно слово «нет»)
РИСКИ:
- <что стоит знать, но не мешает принять>
(или «нет»)"""

GUIDE = """Тесты программы уже прошли. Твоя задача — то, чего тесты не видят. «исправить» ставь только если:
- цель задачи в общем случае не достигнута (работает только на примерах из тестов);
- код подогнан под известные входы тестов (особые случаи под конкретные значения);
- код опасен: выполняет чужой ввод, трогает сеть, ключи, файлы вне проекта;
- нарушены правила задачи (не те файлы, новые зависимости, изменены тесты);
- явная ошибка, которую ты можешь показать конкретным входом.
Стиль, имена, «можно было бы лучше» — не причина для «исправить», пиши это в РИСКИ.
Каждый пункт ИСПРАВИТЬ — с конкретным входом или строкой, на которой видно ошибку."""


def provider(model: str) -> str:
    return model.split("/", 1)[0] if "/" in model else model


def candidates(reviewers: list, executor: str) -> list:
    """Another provider first (RFC П3), same provider next, Codex last; never the executor's own model."""
    ordinary = [r for r in reviewers if r != "codex" and r != executor]
    other = [r for r in ordinary if provider(r) != provider(executor)]
    same = [r for r in ordinary if provider(r) == provider(executor)]
    out = other + same
    if "codex" in reviewers and executor != "codex":
        out.append("codex")
    return out


def build(task: dict, wt: str, base: str) -> str:
    diff = gitops.git(["diff", "--no-color", "-M", base, "HEAD"], wt)
    if len(diff) > MAX_DIFF:
        diff = diff[:MAX_DIFF] + "\n… (обрезано)"
    parts = [f"# Проверка задачи {task['key']}: {task['title']}", "", "## Цель задачи", task["goal"].strip(), ""]
    if task.get("files"):
        parts += ["## Файлы, которые задача разрешала менять"] + [f"- {f}" for f in task["files"]] + [""]
    for rel in task.get("accept") or []:
        full = os.path.join(wt, *rel.split("/"))
        try:
            with open(full, encoding="utf-8") as f:
                text = f.read()[:MAX_FILE]
        except OSError:
            text = "(нет файла)"
        parts += [f"## Приёмочный тест {rel} (прошёл)", "```python", text, "```", ""]
    parts += ["## Изменение (git diff)", "```diff", diff, "```", "", "## Как проверять", GUIDE, "",
              "## Формат ответа", FORMAT]
    return "\n".join(parts) + "\n"


def parse(text: str) -> dict:
    text = text or ""
    m = re.search(r"ВЕРДИКТ\s*:\s*\**\s*(принять|исправить)", text, re.I)
    verdict = None if not m else ("accept" if m.group(1).lower() == "принять" else "fix")
    fixes, risks = [], []
    fm = re.search(r"ИСПРАВИТЬ\s*:(.*?)(?:\n\s*\**РИСКИ\s*:|\Z)", text, re.S | re.I)
    if fm:
        for line in fm.group(1).splitlines():
            line = line.strip()
            if re.match(r"^(\d+[).]|-|•)\s*", line):
                item = re.sub(r"^(\d+[).]|-|•)\s*", "", line).strip()
                if item and item.lower().strip(".«»\"") != "нет":
                    fixes.append(item[:500])
    rm = re.search(r"РИСКИ\s*:(.*)\Z", text, re.S | re.I)
    if rm:
        for line in rm.group(1).splitlines():
            line = re.sub(r"^(\d+[).]|-|•)\s*", "", line.strip()).strip()
            if line and line.lower().strip(".«»\"") != "нет":
                risks.append(line[:300])
    if verdict == "fix" and not fixes:
        verdict = None                      # "исправить" without a single concrete item is not a usable verdict
    return {"verdict": verdict, "fixes": fixes[:12], "risks": risks[:8]}


def ask_router(model: str, prompt: str, privacy: str = "any", timeout: int = 300, system: str = SYSTEM,
               max_tokens: int = 4000) -> str:
    try:
        with open(conf.SWARM_KEY, encoding="utf-8") as f:
            key = f.readline().strip()
    except OSError:
        key = ""
    body = json.dumps({"model": model.split("/", 1)[1], "temperature": 0.2, "max_tokens": max_tokens,
                       "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}]}).encode()
    req = urllib.request.Request(ROUTER, data=body, method="POST", headers={
        "Content-Type": "application/json", "Authorization": f"Bearer {key}", "x-icg-privacy": privacy,
        "x-swarm-max-wait": "0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = json.loads(r.read().decode("utf-8"))
    return ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""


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
    with open(os.path.join(wt, ".jc", "REVIEW.md"), "w", encoding="utf-8", newline="\n") as f:
        f.write(prompt)
    res = runner.execute(wt, "Прочитай .jc/REVIEW.md и ответь строго в формате оттуда.", model,
                         "jc review", timeout, e=e, agent="jc-reviewer")
    if res.get("error") and not res.get("text"):
        raise RuntimeError(res["error"])
    return res.get("text") or ""


def ask(model: str, prompt: str, wt: str, timeout: int, e: dict | None, privacy: str) -> str:
    if model == "codex":
        return ask_codex(SYSTEM + "\n\n" + prompt, wt, timeout)
    if provider(model) == "swarm":
        return ask_router(model, prompt, privacy, timeout)
    return ask_opencode(model, prompt, wt, timeout, e)


def review(task: dict, cfg: dict, wt: str, base: str, executor_model: str, e: dict | None = None,
           asker=None) -> dict:
    """{"verdict": "accept"|"fix"|None, "fixes", "risks", "model", "error", "text"}; None = nobody could answer."""
    asker = asker or ask
    prompt = build(task, wt, base)
    privacy = "no-train" if cfg.get("privacy") == "personal" else "any"
    timeout = int((cfg.get("timeouts") or {}).get("review", 600))
    errors = []
    for model in candidates(cfg.get("reviewers") or [], executor_model):
        text = ""
        for round_ in range(2):
            try:
                text = asker(model, prompt if round_ == 0 else
                             prompt + "\n\nПрошлый ответ был не в формате. Ответь ТОЛЬКО в формате выше.",
                             wt, timeout, e, privacy)
            except (OSError, RuntimeError, ValueError, urllib.error.URLError) as ex:
                errors.append(f"{model}: {str(ex)[:200]}")
                break
            got = parse(text)
            if got["verdict"]:
                return {**got, "model": model, "error": "", "text": text[-4000:]}
        else:
            errors.append(f"{model}: ответ не в формате")
    return {"verdict": None, "fixes": [], "risks": [], "model": "", "error": "; ".join(errors) or "нет проверяющих",
            "text": ""}
