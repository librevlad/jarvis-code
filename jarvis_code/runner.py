"""The executor: OpenCode on its background server, one session per attempt.

Checked on OpenCode 2.4.2 (30.11.2026): `opencode service start` keeps a server per XDG profile, `opencode run -s`
from another shell lands in that server's session and streams JSON events (step_start, tool_use, text,
step_finish with tokens), and the owner's window attached to the same server (`jarvis-code ui`) sees the work live.
There is no Python library for the 2.x API; its operations are reached with `opencode api <operationId>`.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
import threading
import time
import urllib.error
import urllib.request

from . import conf, procs


def read_key(name: str) -> str:
    try:
        with open(conf.KEYS, encoding="utf-8-sig") as f:
            for line in f:
                if line.startswith(name + "="):
                    return line.split("=", 1)[1].strip()
    except OSError:
        pass
    return ""


def env(model: str = "") -> dict:
    """The environment of the JARVIS Code profile: keys stay inside this process and its children."""
    e = dict(os.environ)
    for d in ("config", "data", "cache", "state"):
        os.makedirs(os.path.join(conf.PROFILE, d), exist_ok=True)
    e.update(XDG_CONFIG_HOME=os.path.join(conf.PROFILE, "config"), XDG_DATA_HOME=os.path.join(conf.PROFILE, "data"),
             XDG_CACHE_HOME=os.path.join(conf.PROFILE, "cache"), XDG_STATE_HOME=os.path.join(conf.PROFILE, "state"),
             OPENCODE_CONFIG=conf.OC_CONFIG, JC_MODEL=model or conf.DEFAULT_MODELS[0],
             GLM_MODEL=model or conf.DEFAULT_MODELS[0], SWARM_BASE_URL="http://127.0.0.1:18200/v1",
             PYTHONIOENCODING="utf-8")
    for name in ("ZAI_API_KEY", "OPENCODE_API_KEY"):
        value = read_key(name)
        if value:
            e[name] = value
    try:
        with open(conf.SWARM_KEY, encoding="utf-8") as f:
            e["SWARM_API_KEY"] = f.readline().strip() or "none"
    except OSError:
        e["SWARM_API_KEY"] = "none"
    try:
        with open(conf.PW_TOKEN, encoding="utf-8") as f:
            e["PLAYWRIGHT_MCP_EXTENSION_TOKEN"] = f.read().strip()
    except OSError:
        pass
    account = conf.modal_account()                  # heretic 120B on Modal: provider "modal" of the config
    if account:
        e["HERETIC_BASE_URL"] = account["url"] + "/v1"
        try:
            with open(os.path.join(conf.MODAL_KEY_DIR, account.get("key_file") or "modal-agent-key.txt"),
                      encoding="utf-8") as f:
                e["MODAL_AGENT_KEY"] = f.read().strip()
        except OSError:
            pass
    rules_dir = os.path.join(conf.PROFILE, "config", "opencode")
    os.makedirs(rules_dir, exist_ok=True)
    try:                                    # the owner's house rules for every OpenCode of his, as in the GLM setup
        with open(conf.GLOBAL_RULES, encoding="utf-8") as src:
            text = src.read()
        target = os.path.join(rules_dir, "AGENTS.md")
        old = open(target, encoding="utf-8").read() if os.path.exists(target) else ""
        if old != text:
            with open(target, "w", encoding="utf-8", newline="\n") as dst:
                dst.write(text)
    except OSError:
        pass
    return e


def opencode(args, e: dict, cwd: str | None = None, timeout: int = 120) -> tuple:
    return procs.run([conf.OPENCODE, *args], cwd=cwd, timeout=timeout, env=e)


def service(action: str = "status", e: dict | None = None) -> str:
    """status|start|stop of the profile's background server; returns its address or a word."""
    e = e or env()
    rc, out = opencode(["service", action], e, timeout=180)
    text = (out or "").strip().splitlines()
    return text[-1].strip() if text else f"код {rc}"


def ensure_service(e: dict) -> str:
    state = service("status", e)
    if state.startswith("http"):
        return state
    service("start", e)
    for _ in range(60):
        state = service("status", e)
        if state.startswith("http"):
            return state
        time.sleep(2)
    raise RuntimeError(f"фоновый сервер OpenCode не поднялся: {state}")


def interrupt(session: str, e: dict) -> None:
    if session:
        opencode(["api", "session.interrupt", "--param", f"sessionID={session}"], e, timeout=60)


def modal_spend(con, account: dict, now: dt.datetime | None = None) -> float:
    """Estimated Modal spend this calendar month, from the journal: GPU time of attempts and wake-ups, plus the idle
    tail the container keeps after each use (scaledown). An estimate on the safe side, not Modal's bill."""
    now = now or dt.datetime.now().astimezone()
    month = now.strftime("%Y-%m")
    secs, uses = 0.0, 0
    for r in con.execute("select at, data from event where kind='modal'"):
        if not str(r["at"]).startswith(month):
            continue
        d = json.loads(r["data"] or "{}")
        secs += float(d.get("secs") or 0) + float(d.get("wake") or 0)
        uses += 1
    secs += uses * 60 * float(account.get("scaledown_minutes") or 5)
    return secs / 3600 * float(account.get("gpu_usd_per_hour") or 2.5)


def http_json(url: str, body: dict | None = None, headers: dict | None = None, timeout: int = 30):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method="POST" if data else "GET",
                                 headers={"Content-Type": "application/json", **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8") or "{}")


def prepare(model: str, e: dict | None, con=None, wake_minutes: int = 15) -> dict:
    """Get the brain ready before an attempt. modal/*: the budget guard, then wake the A100 (cold start ~90 s);
    own/*: ask the router whether the local model is loaded. A brain that is not ready is a quota-like failure:
    the task waits and its budget is not spent."""
    ok = {"ok": True, "error": "", "quota": False, "wake": 0.0}
    if model.startswith("modal/"):
        account = conf.modal_account()
        if not account:
            return {**ok, "ok": False, "quota": True,
                    "error": "аккаунт Modal не настроен: modal/account.json (образец — modal/account.example.json)"}
        if con is not None and not account.get("paid_allowed"):
            spent, credit = modal_spend(con, account), float(account.get("monthly_credit_usd") or 0)
            if spent >= credit:
                return {**ok, "ok": False, "quota": True,
                        "error": f"Modal: по оценке за месяц потрачено ${spent:.2f} из бесплатных ${credit:.0f}; "
                                 "платное — только если владелец поставит paid_allowed в modal/account.json"}
        started = time.monotonic()
        deadline = started + wake_minutes * 60
        last = ""
        while time.monotonic() < deadline:
            try:
                if (http_json(account["url"] + "/health", timeout=200) or {}).get("status") == "ok":
                    return {**ok, "wake": round(time.monotonic() - started, 1)}
            except (OSError, ValueError) as ex:
                last = str(ex)[:200]
            time.sleep(5)
        return {**ok, "ok": False, "quota": True, "wake": round(time.monotonic() - started, 1),
                "error": f"Modal не проснулся за {wake_minutes} мин: {last}"}
    if model.startswith("own/"):
        key = (e or {}).get("SWARM_API_KEY") or ""
        try:
            http_json("http://127.0.0.1:18200/v1/chat/completions",
                      {"model": model.split("/", 1)[1], "max_tokens": 1, "messages": [{"role": "user", "content": "ok"}]},
                      {"Authorization": f"Bearer {key}", "x-swarm-max-wait": "0"}, timeout=120)
            return ok
        except urllib.error.HTTPError as ex:
            body = ex.read().decode("utf-8", "replace")[:400]
            return {**ok, "ok": False, "quota": True,
                    "error": f"локальная модель {model} не готова (рой {ex.code}): {body}. Запустите её профиль "
                             "(Start-Qwen.ps1 -Profile … или Qwen-Menu)"}
        except (OSError, ValueError) as ex:
            return {**ok, "ok": False, "quota": True, "error": f"рой на ноутбуке не отвечает: {str(ex)[:200]}"}
    return ok


QUOTA_WORDS = ("429", "quota", "rate limit", "rate_limit", "too many requests", "insufficient", "limit reached",
               "overloaded", "1305", "1113", "402", "503")
# The provider cannot be reached (the swarm router went down, the network dropped): like a spent quota, it is not
# the executor's failure — the attempt does not count, the task waits for the next tick (owner, 30.11: the queue
# survives a reboot and a router crash during the work).
NET_WORDS = ("econnrefused", "econnreset", "connection refused", "connectionrefused", "unable to connect",
             "fetch failed", "getaddrinfo", "enotfound", "etimedout", "socket hang up", "connect timeout",
             "network error", "networkerror", "connection error", "connectionerror", "502", "504")


def execute(wt: str, message: str, model: str, title: str, timeout: int, on_session=None, e: dict | None = None,
            agent: str | None = None) -> dict:
    """One message to a new session in the worktree; waits for the end. Never raises for the executor's own faults."""
    if model.startswith("batch/"):                         # one request to the swarm instead of an agent session
        from . import batch
        return batch.execute(wt, message, model, title, timeout, on_session, e, agent)
    e = dict(e or env(model))
    e["PWD"] = wt
    e["JC_MODEL"] = model
    # the window's default agent is `jarvis` (it orchestrates); an executor is always the plain `build`
    argv = [conf.OPENCODE, "run", "--format", "json", "--auto", "--title", title, "-m", model,
            "--agent", agent or "build", message]
    started = time.monotonic()
    res = {"session": "", "text": [], "tools": [], "tokens": 0, "rc": None, "error": "", "timed_out": False,
           "finished": False, "secs": 0.0, "model": model}
    try:
        p = procs.popen(argv, cwd=wt, env=e, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE)
    except OSError as ex:
        res["error"] = f"OpenCode не запустился: {ex}"
        return res
    err_chunks = []

    def drain_err():
        for chunk in iter(lambda: p.stderr.read(4096), b""):
            err_chunks.append(chunk)

    t = threading.Thread(target=drain_err, daemon=True)
    t.start()

    def read_out():
        # Only parses: no callbacks from here (a callback that touched SQLite from this thread raised, the thread
        # died, the pipe filled up and OpenCode hung on its next write — seen live 30.11.2026). Whatever happens,
        # the pipe is drained to the end.
        for raw in iter(p.stdout.readline, b""):
            try:
                parse(raw)
            except Exception as ex:                     # noqa: BLE001 — never stop draining
                res.setdefault("parse_errors", []).append(str(ex)[:200])

    def parse(raw: bytes):
        line = raw.decode("utf-8", "replace").strip()
        if line.startswith("{"):
            try:
                ev = json.loads(line)
            except ValueError:
                return
            sid = ev.get("sessionID") or ""
            if sid and not res["session"]:
                res["session"] = sid
            part = ev.get("part") or {}
            kind = ev.get("type")
            if kind == "text" and part.get("text"):
                res["text"].append(part["text"])
            elif kind == "tool_use":
                res["tools"].append(part.get("tool") or "?")
            elif kind == "step_finish":
                tok = part.get("tokens") or {}
                res["tokens"] += int(tok.get("input") or 0) + int(tok.get("output") or 0)
                if part.get("reason") == "stop":
                    res["finished"] = True
            elif kind == "error":
                res["error"] = json.dumps(ev.get("error") or part or ev, ensure_ascii=False)[:600]

    reader = threading.Thread(target=read_out, daemon=True)
    reader.start()
    reported = False
    deadline = started + timeout
    while True:                         # the caller's callback runs here, in the caller's thread
        try:
            p.wait(timeout=1.0)
            break
        except subprocess.TimeoutExpired:
            pass
        if res["session"] and not reported and on_session:
            on_session(res["session"])
            reported = True
        if time.monotonic() > deadline:
            res["timed_out"] = True
            interrupt(res["session"], e)
            procs.kill_tree(p.pid)
            try:
                p.wait(timeout=30)
            except subprocess.TimeoutExpired:
                pass
            break
    reader.join(timeout=30)
    if res["session"] and not reported and on_session:
        on_session(res["session"])
    t.join(timeout=5)
    res["rc"] = p.returncode
    res["secs"] = round(time.monotonic() - started, 1)
    stderr = b"".join(err_chunks).decode("utf-8", "replace").strip()
    if not res["error"] and (p.returncode not in (0, None) or (not res["finished"] and not res["timed_out"])):
        res["error"] = (stderr[-600:] or f"OpenCode завершился с кодом {p.returncode} без ответа")
    if res["timed_out"]:
        res["error"] = res["error"] or f"исполнитель не уложился в {timeout} с"
    res["text"] = "\n".join(res["text"]).strip()
    low = (res["error"] or "").lower()
    res["quota"] = bool(res["error"]) and any(w in low for w in QUOTA_WORDS + NET_WORDS)
    return res
