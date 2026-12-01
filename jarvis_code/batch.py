"""Batch executor (owner, 1.12.2026: «Задействуй пакетных исполнителей: подготовленный контекст → запрос модели →
готовый патч или решение → штатная приёмка. Используй разрешённые интерфейсы поставщиков»).

One request to a model through the owner's ICG router (its OpenAI-compatible API, the providers' own free tiers and
limits) instead of an agent session: the task packet and the full text of the project files it names go in one
prompt; the answer is the full new text of every file the model changes; those files are written into the attempt's
own worktree, and the usual gates В0–В3 judge them like any executor's work. Model names `batch/<router model>`
(`batch/smart` — the router picks). Fast and cheap for small, well-specified tasks; a task that needs to run code
to find its way is for the agent executors.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.request

from . import conf

URL = "http://127.0.0.1:18200/v1/chat/completions"
MAX_CONTEXT = 120_000                    # characters of project files in one prompt
FILE_RE = re.compile(r"^=== FILE: (.+?) ===[ \t]*\n(.*?)\n=== END ===[ \t]*$", re.S | re.M)
PROMPT = """Ты — исполнитель JARVIS Code в пакетном режиме: у тебя нет инструментов и запуска команд, только этот
запрос. Сделай задачу ниже, меняя только нужные файлы. Ответ — полный новый текст каждого файла, который ты меняешь
или создаёшь, строго в таком виде (ничего, кроме этих блоков и пары строк пояснения в конце):

=== FILE: путь/от/корня/проекта.py ===
<полный текст файла>
=== END ===

Не сокращай файлы и не пиши «остальное без изменений»: файл записывается целиком из твоего ответа. Приёмочные тесты
задачи не меняй.

# Задача
{task}

# Файлы проекта, названные в задаче
{files}
"""


def files_for(wt: str, message: str) -> list:
    """Tracked files of the worktree that the task text names, most specific first, within MAX_CONTEXT."""
    try:
        tracked = subprocess.run(["git", "ls-files"], cwd=wt, capture_output=True, text=True, timeout=60,
                                 creationflags=conf.NO_WINDOW).stdout.split("\n")
    except (OSError, subprocess.SubprocessError):
        return []
    named = sorted({p for p in tracked if p and p in message}, key=lambda p: (-len(p), p))
    out, total = [], 0
    for p in named:
        try:
            with open(os.path.join(wt, p), encoding="utf-8") as f:
                text = f.read()
        except (OSError, UnicodeDecodeError):
            continue
        if total + len(text) > MAX_CONTEXT:
            continue
        out.append((p, text))
        total += len(text)
    return out


def _safe(wt: str, rel: str) -> str | None:
    rel = rel.strip().strip("`").replace("\\", "/")
    if not rel or rel.startswith("/") or re.match(r"^[A-Za-z]:", rel) or ".." in rel.split("/") or \
            rel.startswith(".git/") or rel.startswith(".jc/"):
        return None
    return os.path.join(wt, *rel.split("/"))


def execute(wt: str, message: str, model: str, title: str, timeout: int, on_session=None, e: dict | None = None,
            agent: str | None = None, opener=None) -> dict:
    """runner.execute's contract for a `batch/<model>`: never raises for the model's own faults."""
    started = time.monotonic()
    res = {"session": "", "text": [], "tools": [], "tokens": 0, "rc": None, "error": "", "timed_out": False,
           "finished": False, "secs": 0.0, "model": model}
    opener = opener or urllib.request.urlopen
    files = files_for(wt, message)
    shown = "\n\n".join(f"=== {p} ===\n{t}" for p, t in files) or "(задача не называет существующих файлов)"
    body = {"model": model.split("/", 1)[1] or "smart", "temperature": 0.2, "max_tokens": 16000,
            "messages": [{"role": "user", "content": PROMPT.format(task=message, files=shown)}]}
    try:
        with open(conf.SWARM_KEY, encoding="utf-8") as f:
            key = f.read().strip()
    except OSError:
        key = ""
    privacy = (e or {}).get("JC_PRIVACY") or "no-train"
    req = urllib.request.Request(URL, data=json.dumps(body).encode("utf-8"), headers={
        "Content-Type": "application/json", "Authorization": f"Bearer {key}", "x-icg-privacy": privacy})
    try:
        with opener(req, timeout=max(60, min(int(timeout or 600), 900))) as r:
            data = json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as ex:
        res.update(error=f"рой ответил {ex.code}", quota=ex.code in (429, 503), secs=time.monotonic() - started)
        return res
    except (OSError, ValueError) as ex:              # the router is down or the answer is not JSON: wait, not a fault
        timed = "timed out" in str(ex).lower()
        res.update(error=f"рой недоступен: {str(ex)[:200]}", quota=not timed, timed_out=timed,
                   secs=time.monotonic() - started)
        return res
    answer = ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
    res["tokens"] = int((data.get("usage") or {}).get("total_tokens") or 0)
    res["text"] = [answer[-4000:]]
    res["secs"] = time.monotonic() - started
    blocks = FILE_RE.findall(answer)
    if not blocks:
        res.update(error="пакетный ответ без блоков файлов", rc=1, finished=True)
        return res
    written = []
    for rel, text in blocks:
        path = _safe(wt, rel)
        if path is None:
            res.update(error=f"путь вне проекта в ответе: {rel[:120]}", rc=1, finished=True)
            return res
        os.makedirs(os.path.dirname(path) or wt, exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write(text if text.endswith("\n") else text + "\n")
        written.append(rel.strip())
    res["tools"] = [f"write {w}" for w in written] + [f"router model {data.get('model') or '?'}"]
    res.update(rc=0, finished=True)
    return res
