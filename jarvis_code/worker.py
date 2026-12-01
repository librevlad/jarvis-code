"""JARVIS Network worker: this computer executes attempts for a JARVIS master (network.py).

Runs from the kit the master served (JC_HOME = the worker's folder, PYTHONPATH = kit/<version>), started by the
Windows scheduler at logon and every 10 minutes (one instance at a time). Each round:
1. hello to every master in worker.json, in order — the device owner's own master first, so his tasks come first;
2. the master's code is newer — download it (git archive), switch, restart;
3. the PAUSE file exists (the desktop shortcut) or this computer's own JARVIS Code is running a project — report it,
   take nothing: the person at this computer comes first;
4. otherwise claim a lease: unpack the project tree at the attempt's base, run the same OpenCode executor as the
   master (runner.execute) at below-normal priority with this computer's own quota, send the patch back.
The master judges the result; nothing here decides "done". A model that answers "quota" rests 30 minutes here.

The same kit is also this computer's own JARVIS Code (owner, 1.12.2026: «У [коллеги] должен появиться собственный
полноценный JARVIS Code, а не только воркер моей сети»): the `jarvis-code` command and the window run it with this
folder as JC_HOME — its own projects, journal, memory and OpenCode login, which never go to any master.
"""
from __future__ import annotations

import ctypes
import io
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import zipfile

from . import conf, gitops, procs, runner

POLL = 20
REST = 1800
DEFAULT_MODELS = ["opencode/big-pickle", "opencode/deepseek-v4.1-flash-free"]


def home(*parts) -> str:
    return os.path.join(conf.HOME, *parts)


def log(text: str) -> None:
    os.makedirs(home("logs"), exist_ok=True)
    with open(home("logs", "worker.log"), "a", encoding="utf-8") as f:
        f.write(f"[{conf.now()[:19]}] {text}\n")


def settings() -> dict:
    with open(home("worker.json"), encoding="utf-8-sig") as f:      # a BOM from PowerShell 5.1 is tolerated
        return json.load(f)


def paused() -> bool:
    return os.path.exists(home("PAUSE"))


def version() -> str:
    try:
        with open(home("kit", "current.txt"), encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def _req(master: dict, path: str, body=None, timeout: int = 60, raw: bool = False):
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(master["url"].rstrip("/") + path, data=data, method="GET" if body is None else "POST",
                                 headers={"Authorization": f"Bearer {master['token']}",
                                          "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        payload = r.read()
        return (payload, dict(r.headers)) if raw else json.loads(payload.decode("utf-8") or "{}")


# ---- what this computer has ---------------------------------------------------------------------------------------
_static = {}
_found = {"at": 0.0, "models": []}
FREE = re.compile(r"^opencode/([\w.\-]+-free|big-pickle)$")


def discover(run=None) -> list:
    """The free OpenCode Zen models this computer's OpenCode offers now (with its owner's login or anonymously),
    asked once an hour: `opencode models`. Paid models are left out — the device owner's money is not ours."""
    if _found["models"] and time.time() - _found["at"] < 3600:
        return _found["models"]
    run = run or (lambda: subprocess.run([conf.OPENCODE, "models", "--standalone"], env=runner.env(),
                                         capture_output=True, text=True, encoding="utf-8", errors="replace",
                                         timeout=180, creationflags=conf.NO_WINDOW).stdout)
    try:
        found = [line.strip() for line in run().splitlines() if FREE.match(line.strip())]
    except (OSError, subprocess.TimeoutExpired):
        found = []
    if found:
        _found.update(at=time.time(), models=found)
    return _found["models"]


def caps(rest: dict) -> dict:
    if not _static:
        class Mem(ctypes.Structure):
            _fields_ = [("len", ctypes.c_ulong), ("load", ctypes.c_ulong), ("total", ctypes.c_ulonglong),
                        ("avail", ctypes.c_ulonglong), ("pf", ctypes.c_ulonglong), ("apf", ctypes.c_ulonglong),
                        ("v", ctypes.c_ulonglong), ("av", ctypes.c_ulonglong), ("x", ctypes.c_ulonglong)]
        m = Mem()
        m.len = ctypes.sizeof(Mem)
        try:
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m))
            ram = round(m.total / 2 ** 30)
        except (AttributeError, OSError):
            ram = 0
        try:
            gpu = subprocess.run(["powershell", "-NoProfile", "-Command",
                                  "(Get-CimInstance Win32_VideoController).Name -join ', '"], capture_output=True,
                                 text=True, timeout=30, creationflags=conf.NO_WINDOW).stdout.strip()
        except (OSError, subprocess.TimeoutExpired):
            gpu = ""
        _static.update(cpu=os.cpu_count(), ram_gb=ram, gpu=gpu, opencode=os.path.exists(conf.OPENCODE),
                       codex=bool(shutil.which("codex") or shutil.which("codex.cmd")), host=os.environ.get("COMPUTERNAME", ""))
    now = time.time()
    models = settings().get("models") or discover() or DEFAULT_MODELS
    return {**_static, "models": [m for m in models if float(rest.get(m, 0)) <= now],
            "resting": {m: int(t - now) for m, t in rest.items() if float(t) > now}}


# ---- one attempt --------------------------------------------------------------------------------------------------
def execute(master: dict, lease: dict, rest: dict, executor=None) -> dict:
    executor = executor or runner.execute
    wt = home("work", lease["id"])
    shutil.rmtree(wt, ignore_errors=True)
    os.makedirs(wt)
    payload, _ = _req(master, f"/v1/lease/{lease['id']}/base", raw=True, timeout=300)
    zipfile.ZipFile(io.BytesIO(payload)).extractall(wt)
    gitops.git(["init", "-q"], wt)
    os.makedirs(os.path.join(wt, ".git", "info"), exist_ok=True)
    with open(os.path.join(wt, ".git", "info", "exclude"), "a", encoding="utf-8") as f:
        f.write(".jc/\n__pycache__/\n*.pyc\n.pytest_cache/\n")
    gitops.git(["add", "-A"], wt)
    gitops.git(["commit", "-q", "--no-verify", "-m", "base"], wt)
    os.makedirs(os.path.join(wt, ".jc"), exist_ok=True)
    with open(os.path.join(wt, ".jc", "TASK.md"), "w", encoding="utf-8", newline="\n") as f:
        f.write(lease.get("packet") or "")
    session = {"id": ""}
    stop = threading.Event()

    def beat():
        while not stop.wait(30):
            try:
                _req(master, f"/v1/lease/{lease['id']}/progress", {"session": session["id"]}, timeout=30)
                # a busy worker is still on the line (30.11: a long attempt showed the PC as gone)
                _req(master, "/v1/hello", {"caps": caps(rest), "paused": paused(), "busy": True, "version": version()},
                     timeout=30)
            except (OSError, ValueError, urllib.error.URLError):
                pass

    threading.Thread(target=beat, daemon=True).start()
    try:
        _req(master, f"/v1/lease/{lease['id']}/progress", {"session": ""}, timeout=30)
        log(f"задача {lease['title']}: исполнитель {lease['model']}")
        res = executor(wt, lease["message"], lease["model"], lease["title"], int(lease.get("timeout") or 1800),
                       on_session=lambda s: session.update(id=s), e=lease_env(lease["model"]),
                       agent=lease.get("agent") or "build")
    finally:
        stop.set()
    if res.get("quota"):
        rest[lease["model"]] = time.time() + REST
    gitops.git(["add", "-A"], wt)
    patch = gitops.git(["diff", "--cached", "--binary", "HEAD"], wt)
    keep = {k: res.get(k) for k in ("session", "text", "tools", "tokens", "rc", "error", "timed_out", "finished",
                                    "secs", "quota")}
    _req(master, f"/v1/lease/{lease['id']}/result", {"res": keep, "patch": patch}, timeout=300)
    log(f"задача {lease['title']}: отправлено ({len(patch)} знаков патча, ошибка: {(res.get('error') or 'нет')[:120]})")
    shutil.rmtree(wt, ignore_errors=True)
    return res


# ---- updates -----------------------------------------------------------------------------------------------------
def update(master: dict, new: str) -> bool:
    """The master's code changed: unpack it next to the current one, switch, and let the launcher restart."""
    payload, headers = _req(master, "/v1/code", raw=True, timeout=300)
    ver = headers.get("X-JC-Version") or new
    dest = home("kit", ver)
    if not os.path.isdir(dest):
        tmp = dest + ".tmp"
        shutil.rmtree(tmp, ignore_errors=True)
        zipfile.ZipFile(io.BytesIO(payload)).extractall(tmp)
        os.replace(tmp, dest)
    write_config(_req(master, "/v1/opencode", timeout=60))
    rules = os.path.join(dest, "opencode-glm.AGENTS.md")
    if os.path.exists(rules):
        shutil.copyfile(rules, home("opencode-glm.AGENTS.md"))
    with open(home("kit", "current.txt"), "w", encoding="utf-8") as f:
        f.write(ver)
    log(f"код обновлён до {ver[:8]}")
    return True


def own_config(base: dict) -> dict:
    """The OpenCode config of this computer: the master's rules and agents (network.worker_opencode_config: no key and
    no MCP server of the master's owner) plus what the person here needs for his own JARVIS Code — the window's
    agent `jarvis` by default and the MCP server `jc` of this kit (through the launcher, which follows updates)."""
    c = json.loads(json.dumps(base or {}))
    if "jarvis" in (c.get("agents") or {}):
        c["default_agent"] = "jarvis"
    if os.path.exists(home("jc-python.cmd")):                # installs before 1.12.2026 have no launcher yet
        servers = c.setdefault("mcp", {}).setdefault("servers", {})
        servers["jc"] = {"type": "local", "codemode": False, "protocol": "legacy",
                         "command": [os.environ.get("ComSpec") or "cmd.exe", "/c", home("jc-python.cmd"),
                                     "-m", "jarvis_code.mcp_server"],
                         "timeout": {"execution": 1800000}}   # planning: a model reads the code for minutes
    return c


NETWORK_CONFIG = "opencode-network.json"
HERE = os.path.dirname(os.path.abspath(__file__))


def standalone_base() -> dict:
    """The master's part of the config for an install without a master (install.ps1 from GitHub): the repository's
    template opencode-base.json — the rules, agents and permissions a master serves to its workers — with the
    window's prompt from this kit's window.md."""
    with open(os.path.join(HERE, "opencode-base.json"), encoding="utf-8") as f:
        c = json.load(f)
    with open(os.path.join(HERE, "window.md"), encoding="utf-8") as f:
        c.setdefault("agents", {}).setdefault("jarvis", {"mode": "primary"})["system"] = f.read().strip()
    return c


def write_config(base: dict) -> str:
    """Two OpenCode configs: this computer's own (the window, its own JARVIS Code) and the network's — the master's
    config as it came, for the executors of the master's tasks: they get no tool of the local JARVIS Code, so a task
    of the network cannot look into the projects of the person here."""
    for name, data in ((NETWORK_CONFIG, base or {}), ("opencode-jarvis-code.json", own_config(base))):
        with open(home(name + ".tmp"), "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        os.replace(home(name + ".tmp"), home(name))
    return home("opencode-jarvis-code.json")


def join(inv: dict) -> dict:
    """An invitation accepted on this computer: its master goes into worker.json after the masters this computer
    already serves — they keep their order, and the first ones are asked for tasks first; the same master again
    (a repeated or renewed invitation) replaces its old entry. One computer can so serve several networks."""
    try:
        cfg = settings()
    except (OSError, ValueError):
        cfg = {}
    masters = [m for m in cfg.get("masters") or [] if m.get("url") != inv["master"]]
    masters.append({"url": inv["master"], "token": inv["token"], "worker": inv["worker"]})
    cfg.update(name=inv.get("name") or cfg.get("name") or "", masters=masters)
    with open(home("worker.json") + ".tmp", "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=1)
    os.replace(home("worker.json") + ".tmp", home("worker.json"))
    return cfg


def lease_env(model: str) -> dict:
    """The environment of an executor of the master's task: the network's config when there is one."""
    e = runner.env(model)
    if os.path.exists(home(NETWORK_CONFIG)):
        e["OPENCODE_CONFIG"] = home(NETWORK_CONFIG)
    return e


def own_work() -> str:
    """The project this computer's own JARVIS Code is running now ("" — none): its run holds <project>.lock in
    this folder's profile. Network slots (<project>@<worker>) and short integration locks are not its own work."""
    if not os.path.isdir(conf.LOCK_DIR):
        return ""
    for fn in sorted(os.listdir(conf.LOCK_DIR)):
        name = fn[:-5]
        if not fn.endswith(".lock") or "@" in name or name.endswith(".integ"):
            continue
        try:
            with open(os.path.join(conf.LOCK_DIR, fn), encoding="utf-8") as f:
                pid = int(f.read().strip() or 0)
        except (OSError, ValueError):
            continue
        if pid and procs.pid_alive(pid):
            return name
    return ""


def restart() -> None:
    launcher = home("worker-run.vbs")
    if os.path.exists(launcher):
        subprocess.Popen(["wscript.exe", launcher], creationflags=0x00000008 | 0x00000200)


# ---- the loop ------------------------------------------------------------------------------------------------------
def one_round(rest: dict, executor=None) -> str:
    did = "idle"
    masters = settings().get("masters") or []
    revoked = 0
    own = own_work()
    for master in masters:
        try:
            hello = _req(master, "/v1/hello", {"caps": caps(rest), "paused": paused(), "busy": False, "own": own,
                                                "version": version()}, timeout=30)
        except urllib.error.HTTPError as ex:
            if ex.code == 401:
                revoked += 1
                log(f"мастер {master.get('url')}: приглашение отозвано или ключ неверен")
            else:
                log(f"мастер {master.get('url')}: ответ {ex.code}")
            continue
        except (OSError, ValueError, urllib.error.URLError) as ex:
            log(f"мастер {master.get('url')} недоступен: {str(ex)[:150]}")
            continue
        code = hello.get("code") or ""
        if code and version() and code != version():
            if update(master, code):
                return "updated"
        if paused():
            return "paused"
        if own:
            return "own"
        try:
            lease = _req(master, "/v1/claim", {}, timeout=30).get("lease")
        except (OSError, ValueError, urllib.error.URLError) as ex:
            log(f"мастер {master.get('url')}: задачу взять не вышло: {str(ex)[:150]}")
            continue
        if lease:
            try:
                execute(master, lease, rest, executor)
            except Exception as ex:                     # noqa: BLE001 — the master sees the silence and moves on
                log(f"задача {lease.get('title')}: сбой воркера {type(ex).__name__}: {str(ex)[:300]}")
            return "worked"
    return "revoked" if masters and revoked == len(masters) else did


def single() -> bool:
    """One worker per computer: a live holder of the lock — this start ends at once."""
    path = home("worker.lock")
    try:
        with open(path, encoding="utf-8") as f:
            pid = int(f.read().strip() or 0)
        if pid and pid != os.getpid() and procs.pid_alive(pid):
            return False
    except (OSError, ValueError):
        pass
    with open(path, "w", encoding="utf-8") as f:
        f.write(str(os.getpid()))
    return True


def main() -> int:
    if not single():
        return 0
    log(f"воркер запущен (код {version()[:8] or 'без версии'})")
    rest = {}
    while True:
        try:
            what = one_round(rest)
        except Exception as ex:                         # noqa: BLE001 — never die: the next round tries again
            log(f"сбой круга: {type(ex).__name__}: {str(ex)[:300]}")
            what = "error"
        if what == "revoked":
            log("все приглашения этого компьютера отозваны — воркер остановлен")
            return 0
        if what == "updated":
            try:
                os.remove(home("worker.lock"))      # the new process must not find this one holding it
            except OSError:
                pass
            restart()
            return 0
        if what != "worked":
            time.sleep(POLL)


if __name__ == "__main__":
    if sys.argv[1:2] == ["join"]:       # the installer: the invitation in JARVIS_INVITE (base64 of JSON)
        import base64
        join(json.loads(base64.b64decode(os.environ["JARVIS_INVITE"]).decode("utf-8")))
        sys.exit(0)
    if sys.argv[1:2] == ["config"]:     # the installer: python -m jarvis_code.worker config <file> | --standalone
        if sys.argv[2] == "--standalone":
            print(write_config(standalone_base()))
        else:
            with open(sys.argv[2], encoding="utf-8-sig") as f:
                print(write_config(json.load(f)))
        sys.exit(0)
    sys.exit(main())
