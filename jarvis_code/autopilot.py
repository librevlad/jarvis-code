"""Autopilot — JARVIS Code works on its own (owner, 30.11.2026: "JARVIS Code должен работать автономно после
завершения твоей сессии"; "очередь работает автономно, переживает перезапуск, исчерпание квот и отключение
интернета").

The Windows scheduler starts `python -m jarvis_code.autopilot` every 10 minutes and at logon from C:\\work\\local-ai —
the stable copy (install-autopilot.ps1). One tick, for every project in <profile>/autopilot.json:
1. no internet — nothing (attempts would fail and spend their budget): the next tick tries again;
2. the project's lock is held by a live process — that run goes on, nothing to do;
3. open tasks — `run` of the live code, started as a process of its own (the tick does not wait for it): the
   project's own checkout ("live", e.g. C:\\work\\jc-self, where the "auto" mode promotes every accepted task),
   with JC_HOME pointing here for OpenCode, keys and the profile. The last live run crashed (a traceback in its part
   of the run log) — the next run is the stable code of this copy, so a bad self-change cannot stop the queue;
4. no open tasks — the next request from <profile>/backlog/<project>/*.md (by name): `plan`, `approve`, then the
   run of step 3. Planned — the file goes to done/; not planned three times — to failed/.
Quotas need nothing here: every run makes waiting_quota tasks ready again (orchestrator.recover), and a model whose
free quota came back is the first rung of the ladder again.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.request

from . import conf, procs

OPEN = ("ready", "rework", "waiting_quota", "running", "verifying")
NET_CHECK = (("opencode.ai", 443), ("github.com", 443), ("1.1.1.1", 443))
MAX_PLAN_TRIES = 3
CRASH = "Traceback (most recent call last)"


def log(text: str) -> None:
    os.makedirs(os.path.join(conf.PROFILE, "logs"), exist_ok=True)
    with open(os.path.join(conf.PROFILE, "logs", "autopilot.log"), "a", encoding="utf-8") as f:
        f.write(f"[{conf.now()[:19]}] {text}\n")


def config() -> dict:
    try:
        with open(os.path.join(conf.PROFILE, "autopilot.json"), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def online(hosts=NET_CHECK, timeout: float = 5.0) -> bool:
    for host, port in hosts:
        try:
            with socket.create_connection((host, port), timeout=timeout):
                return True
        except OSError:
            continue
    return False


ROUTER = "http://127.0.0.1:18200"


def router_up(timeout: float = 3.0) -> bool:
    try:
        with urllib.request.urlopen(ROUTER + "/health", timeout=timeout) as r:
            return r.status == 200
    except Exception:                                       # noqa: BLE001
        return False


def start_router() -> None:
    """The swarm router the same way Code-With-Swarm.ps1 starts it: pythonw of its venv, its config, its logs. A
    process of its own that outlives this tick (not in the job object of procs)."""
    config = os.path.join(conf.HOME, "swarm", "configs", "icg-laptop.json")
    pyw = os.path.join(conf.HOME, "swarm", ".venv", "Scripts", "pythonw.exe")
    logs = os.path.join(conf.HOME, "logs", "swarm", "icg")
    os.makedirs(logs, exist_ok=True)
    with open(os.path.join(logs, "gateway.out.log"), "ab") as out, open(os.path.join(logs, "gateway.err.log"), "ab") as err:
        subprocess.Popen([pyw, "-m", "swarm.gateway", "--config", config], cwd=conf.HOME, stdout=out, stderr=err,
                         stdin=subprocess.DEVNULL, creationflags=0x00000008 | 0x00000200 | conf.NO_WINDOW)


def ensure_router(up=router_up, start=start_router, wait: int = 40, sleep=time.sleep) -> str:
    """After a reboot nobody starts the swarm router (only Code-With-Swarm.ps1 does), and with the free OpenCode
    quota spent it is the only executor and reviewer left: the autopilot brings it up."""
    if up():
        return "up"
    if not os.path.exists(os.path.join(conf.HOME, "swarm", "configs", "icg-laptop.json")):
        return "no_config"
    start()
    for _ in range(wait):
        sleep(1)
        if up():
            log("рой не отвечал — запущен заново")
            return "started"
    log("рой не отвечал и не поднялся за 40 с: см. logs/swarm/icg/gateway.err.log")
    return "failed"


def busy(name: str) -> int:
    """PID of a live process that holds the project's lock, or 0."""
    try:
        with open(os.path.join(conf.LOCK_DIR, f"{name}.lock"), encoding="utf-8") as f:
            pid = int(f.read().strip() or 0)
    except (OSError, ValueError):
        return 0
    return pid if pid and procs.pid_alive(pid) else 0


def busy_any(name: str) -> int:
    """The project's own run or any of its JARVIS Network slots (<project>@<worker>.lock) is alive."""
    pid = busy(name)
    if pid or not os.path.isdir(conf.LOCK_DIR):
        return pid
    for fn in os.listdir(conf.LOCK_DIR):
        if fn.startswith(name + "@") and fn.endswith(".lock"):
            pid = busy(fn[:-5])
            if pid:
                return pid
    return 0


def claimable(name: str) -> int:
    """Tasks a new slot could take now (ready or to rework); the slot itself checks independence when it claims."""
    if not os.path.exists(conf.DB_PATH):
        return 0
    con = sqlite3.connect(f"file:{conf.DB_PATH}?mode=ro", uri=True, timeout=30)
    try:
        return int(con.execute("select count(*) from task t join project p on p.id=t.project_id where p.name=? and "
                               "t.state in ('ready','rework')", (name,)).fetchone()[0])
    finally:
        con.close()


def network_tick(projects: dict, spawner, done: list) -> None:
    """JARVIS Network on the master: keep the service up and open to the tailnet, and give every worker that is on
    the line and free a slot in a project it may work on (autopilot.json "network": true, network.json projects)."""
    from . import network
    workers = network.config().get("workers") or {}
    if not workers:
        return
    port = int(network.config().get("port") or network.PORT)
    local = int(network.config().get("local_port") or network.LOCAL_PORT)
    if not network.up(local):
        spawner(["network", "serve"], conf.ROOT)
        done.append("network_started")
        log(f"сервис JARVIS Network не отвечал — запущен (127.0.0.1:{local}, в сети — порт {port})")
    try:
        st = subprocess.run(["tailscale", "serve", "status"], capture_output=True, text=True, timeout=20,
                            creationflags=conf.NO_WINDOW).stdout
        if f"127.0.0.1:{local}" not in st:
            out = subprocess.run(["tailscale", "serve", "--bg", "--tcp", str(port), f"tcp://127.0.0.1:{local}"],
                                 capture_output=True, text=True, timeout=30, creationflags=conf.NO_WINDOW)
            log(f"tailscale serve для порта {port}: код {out.returncode} {(out.stdout + out.stderr).strip()[:200]}")
    except (OSError, subprocess.TimeoutExpired) as ex:
        log(f"tailscale serve недоступен: {ex}")
    for wid in workers:
        if not network.available(wid) or any(busy(f"{p}@{wid}") for p in projects):
            continue
        for name, pc in projects.items():
            if not pc.get("network") or not network.allowed(wid, name) or not claimable(name):
                continue
            log_file = os.path.join(conf.PROFILE, "logs", f"{name}@{wid}.log")
            pid = spawner(["run", name, "--worker", wid, "--log", log_file], live_root(pc))
            log(f"{name}: слот воркера {wid} открыт (процесс {pid})")
            done.append(f"{name}@{wid}:run")
            break


def open_tasks(name: str) -> int:
    if not os.path.exists(conf.DB_PATH):
        return 0
    con = sqlite3.connect(f"file:{conf.DB_PATH}?mode=ro", uri=True, timeout=30)
    try:
        row = con.execute("select count(*) from task t join project p on p.id=t.project_id where p.name=? and "
                          f"t.state in ({','.join('?' * len(OPEN))})", (name, *OPEN)).fetchone()
        return int(row[0])
    finally:
        con.close()


def backlog_dir(name: str) -> str:
    return os.path.join(conf.PROFILE, "backlog", name)


def next_request(name: str) -> str:
    d = backlog_dir(name)
    names = sorted(n for n in os.listdir(d) if n.endswith(".md")) if os.path.isdir(d) else []
    return os.path.join(d, names[0]) if names else ""


def _move(path: str, sub: str) -> None:
    dest = os.path.join(os.path.dirname(path), sub)
    os.makedirs(dest, exist_ok=True)
    shutil.move(path, os.path.join(dest, os.path.basename(path)))


def call(args: list, code_root: str) -> tuple:
    """Run `python -m jarvis_code <args>` from `code_root` with this environment; (rc, output)."""
    python = conf.VENV_PYTHON if os.path.exists(conf.VENV_PYTHON) else sys.executable
    env = dict(os.environ, PYTHONPATH=code_root, JC_HOME=conf.HOME, PYTHONIOENCODING="utf-8")
    p = subprocess.run([python, "-m", "jarvis_code", *args], cwd=code_root, env=env, capture_output=True,
                       creationflags=conf.NO_WINDOW)
    return p.returncode, (p.stdout + p.stderr).decode("utf-8", "replace")


def _log_tail(path: str, start: int) -> str:
    try:
        with open(path, "rb") as f:
            f.seek(start)
            return f.read().decode("utf-8", "replace")
    except OSError:
        return ""


def _size(path: str) -> int:
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def live_root(pc: dict) -> str:
    live = pc.get("live") or ""
    return live if live and os.path.isfile(os.path.join(live, "jarvis_code", "__main__.py")) else conf.ROOT


def jc(args: list, pc: dict, caller=call, log_file: str = "") -> tuple:
    """The live code first; a crash (a traceback) — once more with the stable code of this copy."""
    live = live_root(pc)
    start = _size(log_file) if log_file else 0
    rc, out = caller(args, live)
    crashed = CRASH in out or (log_file and CRASH in _log_tail(log_file, start))
    if crashed and os.path.normcase(live) != os.path.normcase(conf.ROOT):
        log(f"живая версия ({live}) упала на «{' '.join(args[:2])}» — запасная из {conf.ROOT}")
        rc, out = caller(args, conf.ROOT)
    return rc, out


def spawn(args: list, code_root: str) -> int:
    """`python -m jarvis_code <args>` as a process of its own: it outlives this tick, so the next ticks still check
    the router, give the control loop its turn and move the other projects while the executors work (30.11: a
    run that held the tick for hours froze all of that)."""
    python = conf.VENV_PYTHON if os.path.exists(conf.VENV_PYTHON) else sys.executable
    env = dict(os.environ, PYTHONPATH=code_root, JC_HOME=conf.HOME, PYTHONIOENCODING="utf-8")
    p = subprocess.Popen([python, "-m", "jarvis_code", *args], cwd=code_root, env=env, stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         creationflags=0x00000008 | 0x00000200 | conf.NO_WINDOW)   # detached, own group, no window
    return p.pid


def _runs_path() -> str:
    return os.path.join(conf.PROFILE, "autopilot-runs.json")


def _runs() -> dict:
    try:
        with open(_runs_path(), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def run_project(name: str, pc: dict, spawner=spawn) -> str:
    """Start the project's run and return; which code runs it: the live one, unless the last run of the live code
    crashed (a traceback in its part of the log) — then the stable one, and the other way round."""
    log_file = os.path.join(conf.PROFILE, "logs", f"{name}.log")
    live, runs = live_root(pc), _runs()
    root, last = live, runs.get(name) or {}
    if last and CRASH in _log_tail(log_file, int(last.get("offset", 0))):
        crashed = last.get("root", live)
        root = conf.ROOT if os.path.normcase(crashed) == os.path.normcase(live) else live
        log(f"{name}: прошлая работа ({crashed}) упала — теперь {root}")
    offset = _size(log_file)
    pid = spawner(["run", name, "--log", log_file], root)
    runs[name] = {"root": root, "offset": offset, "pid": pid, "at": conf.now()}
    with open(_runs_path(), "w", encoding="utf-8") as f:
        json.dump(runs, f, ensure_ascii=False, indent=1)
    log(f"{name}: работа запущена ({open_tasks(name)} открытых задач, процесс {pid}, код {root})")
    return root


def plan_request(name: str, pc: dict, path: str, caller=call) -> bool:
    tries_path = os.path.join(backlog_dir(name), ".tries.json")
    try:
        with open(tries_path, encoding="utf-8") as f:
            tries = json.load(f)
    except (OSError, ValueError):
        tries = {}
    base = os.path.basename(path)
    log(f"{name}: планирую просьбу {base}")
    rc, out = jc(["plan", name, "--request-file", path], pc, caller)
    ok = rc == 0 and "черновик" in out
    if ok:
        rc, out = jc(["approve", name], pc, caller)
        ok = rc == 0 and "утверждён" in out
    if ok:
        _move(path, "done")
        tries.pop(base, None)
        log(f"{name}: просьба {base} спланирована и утверждена")
    else:
        tries[base] = tries.get(base, 0) + 1
        log(f"{name}: просьба {base} не спланирована ({tries[base]}/{MAX_PLAN_TRIES}): {out.strip()[-400:]}")
        if tries[base] >= MAX_PLAN_TRIES:
            _move(path, "failed")
            tries.pop(base, None)
    os.makedirs(os.path.dirname(tries_path), exist_ok=True)
    with open(tries_path, "w", encoding="utf-8") as f:
        json.dump(tries, f, ensure_ascii=False)
    return ok


def control(name: str, pc: dict, caller, done: list) -> bool:
    """The controlling model's turn, once the live code has one (`jarvis-code control <project>`, built by JARVIS
    Code itself from the backlog): it decides — brains, retries, plans, models, talks to ChatGPT — and the program's
    own steps below do the mechanics. No such command yet (argparse: invalid choice) — nothing; it crashed — the
    stable steps go on anyway."""
    rc, out = caller(["control", name], live_root(pc))
    if rc == 2 and "invalid choice" in out:
        return False
    if CRASH in out:
        log(f"{name}: управляющий цикл упал: {out.strip()[-400:]}")
        done.append(f"{name}:control_crashed")
        return False                       # the stable steps (backlog too) go on without it
    log(f"{name}: управляющий цикл, код {rc}: {out.strip()[-300:]}")
    done.append(f"{name}:control")
    return True                            # the loop owns the backlog: goals come from it


STABLE_AGE = 1800


def _git(args, cwd) -> str:
    p = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                       timeout=120, creationflags=conf.NO_WINDOW)
    if p.returncode:
        raise RuntimeError((p.stderr or p.stdout).strip()[-300:])
    return p.stdout.strip()


def advance_stable(check=None, now=None) -> str:
    """The single line of JARVIS Code is jc-self (owner, 1.12.2026). What runs it — this autopilot, the network
    service, the workers' kit, the jarvis-code command and the window — runs from a stable copy of that line
    (autopilot.json "stable": {"path", "source", "project"}), which follows it with a delay: a head of the source
    that stayed its head for STABLE_AGE while the live run did not crash goes to the stable copy, and the stable copy
    must start (import every module, `status`) or it goes back to where it was."""
    st = config().get("stable") or {}
    path, source, proj = st.get("path"), st.get("source"), st.get("project") or "jc-self"
    if not path or not source or not os.path.isdir(path) or not os.path.isdir(source):
        return "no_stable"
    now = time.time() if now is None else now
    head, cur = _git(["rev-parse", "HEAD"], source), _git(["rev-parse", "HEAD"], path)
    if head == cur:
        return "same"
    runs = _runs()
    seen = runs.setdefault("_stable", {})
    if seen.get("bad") == head:
        return "bad"                                          # this commit already failed to start here
    if seen.get("candidate") != head:
        seen.update(candidate=head, since=now)
        _save_runs(runs)
        return "waiting"
    if now - float(seen.get("since") or now) < STABLE_AGE:
        return "waiting"
    last = runs.get(proj) or {}
    log_file = os.path.join(conf.PROFILE, "logs", f"{proj}.log")
    if last and CRASH in _log_tail(log_file, int(last.get("offset", 0))):
        return "live_crashed"
    _git(["checkout", "-q", "--detach", head], path)
    if check is None:
        from . import orchestrator
        check = orchestrator.smoke
    problem = check(path, proj)
    if problem:
        _git(["checkout", "-q", "--detach", cur], path)
        seen["bad"] = head
        _save_runs(runs)
        log(f"устойчивая копия: {head[:8]} не запустилась — осталась {cur[:8]}: {problem[:300]}")
        return "rolled_back"
    seen.pop("candidate", None)
    _save_runs(runs)
    log(f"устойчивая копия {path}: {cur[:8]} → {head[:8]} (новый код jc-self проработал {STABLE_AGE // 60} мин без сбоя)")
    return "advanced"


def _save_runs(runs: dict) -> None:
    with open(_runs_path(), "w", encoding="utf-8") as f:
        json.dump(runs, f, ensure_ascii=False, indent=1)


def tick(caller=call, is_online=online, router=None, spawner=None) -> list:
    """One pass over the projects; returns what was done, for the log and the tests."""
    router, spawner = router or ensure_router, spawner or spawn
    done = []
    projects = (config().get("projects") or {})
    if not projects:
        return done
    if not is_online():
        log("нет сети — следующий заход через 10 минут")
        return ["offline"]
    if router() == "started":
        done.append("router_started")
    try:
        if advance_stable() in ("advanced", "rolled_back"):
            done.append("stable")
    except Exception as ex:                                 # noqa: BLE001 — the stable copy must not stop the queue
        log(f"устойчивая копия: сбой: {type(ex).__name__}: {str(ex)[:300]}")
    try:
        network_tick(projects, spawner, done)
    except Exception as ex:                                 # noqa: BLE001 — the network must not stop the queue
        log(f"JARVIS Network: сбой захода: {type(ex).__name__}: {str(ex)[:300]}")
    ctl = {}
    try:
        from . import console
        ctl = console.tick(projects, log)                   # ChatGPT and the panel: state out, control in
    except Exception as ex:                                 # noqa: BLE001 — the console must not stop the queue
        log(f"пульт: сбой: {type(ex).__name__}: {str(ex)[:300]}")
    try:
        local_slots(projects, ctl.get("slots"), spawner, done)
    except Exception as ex:                                 # noqa: BLE001
        log(f"местные потоки: сбой: {type(ex).__name__}: {str(ex)[:300]}")
    for name, pc in projects.items():
        controlled = control(name, pc, caller, done)
        pid = busy(name)
        if pid:
            done.append(f"{name}:busy")
            continue
        if not open_tasks(name):
            req = "" if controlled else next_request(name)
            if not req:
                done.append(f"{name}:idle")
                continue
            if not plan_request(name, pc, req, caller):
                done.append(f"{name}:plan_failed")
                continue
            done.append(f"{name}:planned")
        run_project(name, pc, spawner)
        done.append(f"{name}:run")
    try:
        from . import notify
        notify.flush(force=True)
    except Exception:                                       # noqa: BLE001 — the owner's Telegram is not the queue
        pass
    return done


def local_slots(projects: dict, slots, spawner, done: list) -> None:
    """More local runs of a project at once (owner, 1.12.2026: «Начни с трёх, увеличивай по фактической
    производительности»): the main run is the first, slots local2…localN the rest — N from the console note
    («Пульт», `slots`) or autopilot.json "local_slots". Each claims tasks atomically and only independent ones;
    worktrees and the integration lock are the same as for JARVIS Network slots."""
    for name, pc in projects.items():
        n = int(slots or pc.get("local_slots") or 1)
        if n < 2 or not claimable(name) or _paused(name):
            continue
        for i in range(2, n + 1):
            slot = f"local{i}"
            if busy(f"{name}@{slot}"):
                continue
            log_file = os.path.join(conf.PROFILE, "logs", f"{name}@{slot}.log")
            pid = spawner(["run", name, "--slot", slot, "--log", log_file], live_root(pc))
            log(f"{name}: местный поток {slot} запущен (процесс {pid})")
            done.append(f"{name}@{slot}:run")
            if claimable(name) <= i - 1:
                break


def _paused(name: str) -> bool:
    if not os.path.exists(conf.DB_PATH):
        return False
    con = sqlite3.connect(f"file:{conf.DB_PATH}?mode=ro", uri=True, timeout=30)
    try:
        row = con.execute("select paused from project where name=?", (name,)).fetchone()
        return bool(row and row[0])
    finally:
        con.close()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="jarvis_code.autopilot")
    ap.parse_args(argv)
    try:
        log("заход: " + (", ".join(tick()) or "проектов в autopilot.json нет"))
    except Exception as ex:                       # the scheduler shows nothing: the reason goes to the log
        log(f"сбой автопилота: {type(ex).__name__}: {ex}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
