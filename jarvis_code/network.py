"""JARVIS Network — one head, many hands (owner, 30.11.2026).

The master is this JARVIS Code: the leader, the navigator, the queue, the memory, the planning and the acceptance
stay here. A worker is another Windows computer with the same stack (OpenCode and its own free quota, its own
accounts): it only executes attempts. Its result comes back as a patch and goes through the same gates В0–В3 here.

Master (`jarvis-code network serve`, kept alive by the autopilot):
- a small HTTP service on 127.0.0.1:<port>; `tailscale serve` opens it to the owner's tailnet only (no firewall
  rules, nothing on the internet). Every worker has its own token (only its hash is kept here);
- a worker is a slot: the autopilot starts `run <project> --worker <id>` next to the project's own run; the slot
  claims an independent task, and its executor (remote) leaves a lease — the task packet and the project tree at the
  attempt's base — for that worker, waits for its patch and applies it to the attempt's worktree;
- a worker that stays silent is like a spent quota: the attempt does not count, the task waits.
Privacy: a worker gets only the projects listed for it in network.json; keys, memory and the owner's other data
never leave this computer. The worker code itself is served from here (`git archive` of jarvis_code), so the
workers update through Git without access to the private repository.
"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import http.server
import io
import json
import os
import secrets
import shutil
import socketserver
import subprocess
import threading
import time
import uuid
import zipfile

from . import conf, gitops

PORT = 18400                # what the workers see in the tailnet (tailscale serve)
LOCAL_PORT = 18401          # where the service listens, 127.0.0.1 only: on Windows the tailnet listener of
                            # `tailscale serve` takes the same port number for every address (30.11: WinError 10048)
ONLINE_SECS = 90           # a hello within this time — the worker is on the line
CLAIM_WAIT = 600            # a lease nobody took in 10 minutes — the worker is gone
SILENT = 300                # a taken lease without progress for 5 minutes — the worker is gone
KIT = ["jarvis_code", "opencode-glm.AGENTS.md"]
SETUP = os.path.join(os.path.dirname(os.path.abspath(__file__)), "worker-setup.ps1")


# ---- the network's records ----------------------------------------------------------------------------------------
def net_dir(*parts) -> str:
    return os.path.join(conf.PROFILE, "network", *parts)


def config() -> dict:
    try:
        with open(os.path.join(conf.PROFILE, "network.json"), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"port": PORT, "workers": {}}


def save_config(cfg: dict) -> None:
    os.makedirs(conf.PROFILE, exist_ok=True)
    path = os.path.join(conf.PROFILE, "network.json")
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=1)
    os.replace(path + ".tmp", path)


def _sha(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def worker_of(token: str) -> str:
    h = _sha(token or "")
    for wid, w in (config().get("workers") or {}).items():
        if secrets.compare_digest(w.get("token_sha", ""), h):
            return wid
    return ""


def state(wid: str) -> dict:
    try:
        with open(net_dir("workers", f"{wid}.json"), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def available(wid: str) -> bool:
    """On the line, not paused by its owner."""
    st = state(wid)
    return bool(st) and time.time() - float(st.get("seen", 0)) < ONLINE_SECS and not st.get("paused")


def allowed(wid: str, project: str) -> bool:
    w = (config().get("workers") or {}).get(wid) or {}
    p = w.get("projects") or []
    return p == "*" or project in p


def code_version() -> str:
    return gitops.git(["rev-parse", "HEAD"], conf.ROOT).strip()


def opencode_version() -> str:
    """The OpenCode this computer runs; without one — the version the repository is checked with
    (jarvis_code/opencode.version, also what an install without a master takes)."""
    try:
        with open(os.path.join(conf.HOME, "agent", "node_modules", "@opencode", "cli", "package.json"),
                  encoding="utf-8") as f:
            return json.load(f)["version"]
    except (OSError, ValueError, KeyError):
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "opencode.version"), encoding="utf-8") as f:
            return f.read().strip()


def kit_zip() -> bytes:
    """The worker's code: jarvis_code from this copy's HEAD (git archive — nothing else of the repo) and the npm
    package file that installs the same OpenCode as here (agent/ is not in git: it is made here)."""
    data = gitops.git_raw(["archive", "--format=zip", "HEAD", "--", *[p for p in KIT if os.path.exists(
        os.path.join(conf.ROOT, *p.split("/")))]], conf.ROOT, timeout=120)
    ver = opencode_version()
    pkg = {"dependencies": {"@opencode/cli": ver}, "allowScripts": {f"@opencode/cli@{ver}": True}}
    buf = io.BytesIO(data)
    with zipfile.ZipFile(buf, "a", zipfile.ZIP_DEFLATED) as z:
        z.writestr("agent/package.json", json.dumps(pkg, indent=2))
    return buf.getvalue()


def worker_opencode_config() -> dict:
    """The OpenCode config a worker runs with: this one's rules and permissions, but only providers that need no
    key of the owner (the worker's own OpenCode Zen account and quota), no MCP servers of the owner."""
    try:
        with open(conf.OC_CONFIG, encoding="utf-8") as f:
            c = json.load(f)
    except (OSError, ValueError):
        c = {}
    keep = {k: v for k, v in c.items() if k not in ("mcp", "providers", "enabled_providers", "policies",
                                                     "default_agent", "instructions", "model")}
    keep["enabled_providers"] = ["opencode"]
    keep["model"] = "{env:JC_MODEL}"
    # no apiKey pinned to the owner's variable: the worker's OpenCode uses its own login (`opencode auth login`
    # with the device owner's account) or the anonymous free tier
    keep["providers"] = {"opencode": {}}
    if "shell" not in keep:
        keep["shell"] = r"C:\Program Files\Git\bin\bash.exe"
    return keep


# ---- leases: the master's side of a remote attempt --------------------------------------------------------------
def tree_zip(wt: str, paths: list) -> bytes:
    """What a worker gets: the tracked files of this project (git archive — never untracked files, keys or the
    owner's memory), and with `paths` only those paths: the project's network_paths plus the task's own files and
    acceptance tests. Paths that do not exist yet (new files of the task) are skipped."""
    keep = sorted({p.replace("\\", "/").rstrip("/") for p in paths or [] if p and "*" not in p
                   and os.path.exists(os.path.join(wt, *p.split("/")))})
    args = ["archive", "--format=zip", "HEAD"] + (["--", *keep] if paths else [])
    return gitops.git_raw(args, wt, timeout=180)


def remote(wid: str, paths: list | None = None):
    """An executor (runner.execute's signature) that has worker `wid` do the attempt. `paths` — the project's
    network_paths; the orchestrator adds the task's files to execute.extra_paths before each attempt."""

    def execute(wt, message, model, title, timeout, on_session=None, e=None, agent=None):
        have = execute.models()
        if have and model not in have:            # not this device's model (or resting after its quota)
            return {"session": "", "text": "", "tools": [], "tokens": 0, "rc": None, "timed_out": False,
                    "finished": False, "secs": 0.0, "model": model, "quota": True, "worker": wid,
                    "error": f"у воркера {wid} сейчас нет модели {model} (есть: {', '.join(have)})"}
        lid = dt.datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
        d = net_dir("leases", lid)
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "base.zip"), "wb") as f:
            f.write(tree_zip(wt, (list(paths) + list(execute.extra_paths)) if paths else []))
        try:
            with open(os.path.join(wt, ".jc", "TASK.md"), encoding="utf-8") as f:
                packet = f.read()
        except OSError:
            packet = ""
        lease = {"id": lid, "worker": wid, "model": model, "message": message, "title": title, "timeout": timeout,
                 "agent": agent or "build", "packet": packet, "created": time.time(), "status": "new"}
        _write(os.path.join(d, "lease.json"), lease)
        started, reported = time.time(), False
        res = {"session": "", "text": "", "tools": [], "tokens": 0, "rc": None, "error": "", "timed_out": False,
               "finished": False, "secs": 0.0, "model": model, "quota": False, "worker": wid}
        try:
            while True:
                time.sleep(2)
                result = _read(os.path.join(d, "result.json"))
                if result is not None:
                    break
                lease = _read(os.path.join(d, "lease.json")) or lease
                if wid not in (config().get("workers") or {}):
                    return {**res, "error": f"приглашение воркера {wid} отозвано", "quota": True}
                prog = _read(os.path.join(d, "progress.json")) or {}
                if prog.get("session") and on_session and not reported:
                    on_session(prog["session"])
                    reported = True
                now = time.time()
                if lease.get("status") == "new" and now - started > CLAIM_WAIT:
                    return {**res, "error": f"воркер {wid} не взял задачу за {CLAIM_WAIT // 60} мин", "quota": True}
                last = float(prog.get("at") or lease.get("taken") or started)
                if lease.get("status") == "taken" and now - last > SILENT:
                    return {**res, "error": f"воркер {wid} пропал посреди работы (связь, выключение)", "quota": True}
                if now - started > timeout + CLAIM_WAIT:
                    return {**res, "error": f"воркер {wid} не уложился в {timeout} с", "timed_out": True}
            res.update({k: v for k, v in (result.get("res") or {}).items() if k in res})
            res["secs"] = round(time.time() - started, 1)
            if res.get("session") and on_session and not reported:      # a quick attempt ends before a beat
                on_session(res["session"])
            patch = result.get("patch") or ""
            if patch.strip():
                pf = os.path.join(d, "result.patch")
                with open(pf, "w", encoding="utf-8", newline="\n") as f:
                    f.write(patch)
                p = subprocess.run(["git", *gitops.IDENT, "apply", "--binary", "--whitespace=nowarn", pf], cwd=wt,
                                   capture_output=True, timeout=120, creationflags=conf.NO_WINDOW)
                if p.returncode:
                    res["error"] = "патч воркера не применился: " + (p.stderr + p.stdout).decode("utf-8", "replace")[-400:]
                    res["quota"] = False
            return res
        finally:
            lease = _read(os.path.join(d, "lease.json")) or {}
            lease["status"] = "closed"
            _write(os.path.join(d, "lease.json"), lease)
            shutil.rmtree(d, ignore_errors=True)

    execute.worker = wid
    execute.models = lambda: list((state(wid).get("caps") or {}).get("models") or [])   # what it can run now
    execute.extra_paths = []
    return execute


def revoke(wid: str) -> bool:
    """Take an invitation back: its token stops working at once (the worker gets 401), its state is forgotten, a
    slot working with it ends its attempt like a vanished worker (the attempt does not count, the task waits)."""
    cfg = config()
    if wid not in (cfg.get("workers") or {}):
        return False
    del cfg["workers"][wid]
    save_config(cfg)
    try:
        os.remove(net_dir("workers", f"{wid}.json"))
    except OSError:
        pass
    return True


def _read(path: str):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _write(path: str, data) -> None:
    tmp = f"{path}.{threading.get_ident()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    for i in range(20):                  # Windows: a reader holding the file makes replace fail for a moment
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            time.sleep(0.05 * (i + 1))
    os.replace(tmp, path)


_claim = threading.Lock()


def claim(wid: str):
    with _claim:
        root = net_dir("leases")
        for lid in sorted(os.listdir(root)) if os.path.isdir(root) else []:
            path = os.path.join(root, lid, "lease.json")
            lease = _read(path)
            if lease and lease.get("worker") == wid and lease.get("status") == "new":
                lease.update(status="taken", taken=time.time())
                _write(path, lease)
                return lease
    return None


# ---- the HTTP service -------------------------------------------------------------------------------------------
class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "JARVIS-Network/1"

    def log_message(self, fmt, *args):            # the owner's console stays quiet; facts go to the events
        pass

    def _send(self, code: int, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        if ctype == "application/zip":
            self.send_header("X-JC-Version", code_version())
        self.end_headers()
        self.wfile.write(data)

    def _auth(self) -> str:
        h = self.headers.get("Authorization") or ""
        return worker_of(h[7:].strip()) if h.startswith("Bearer ") else ""

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if n > 64 * 1024 * 1024:
            raise ValueError("слишком большой запрос")
        return json.loads(self.rfile.read(n).decode("utf-8") or "{}") if n else {}

    def do_GET(self):
        wid = self._auth()
        if not wid:
            return self._send(401, {"error": "нет доступа"})
        if self.path == "/v1/code":
            return self._send(200, kit_zip(), "application/zip")
        if self.path == "/v1/opencode":
            return self._send(200, worker_opencode_config())
        if self.path == "/v1/setup":                      # the newest installer: an old invitation runs this one
            with open(SETUP, encoding="utf-8") as f:
                return self._send(200, f.read().encode("utf-8"), "text/plain; charset=utf-8")
        parts = self.path.strip("/").split("/")
        if len(parts) == 4 and parts[:2] == ["v1", "lease"] and parts[3] == "base":
            lease = _read(net_dir("leases", parts[2], "lease.json"))
            if not lease or lease.get("worker") != wid:
                return self._send(404, {"error": "нет такой задачи"})
            with open(net_dir("leases", parts[2], "base.zip"), "rb") as f:
                return self._send(200, f.read(), "application/zip")
        return self._send(404, {"error": "нет такого адреса"})

    def do_POST(self):
        wid = self._auth()
        if not wid:
            return self._send(401, {"error": "нет доступа"})
        try:
            body = self._body()
        except ValueError as ex:
            return self._send(400, {"error": str(ex)})
        if self.path == "/v1/hello":
            os.makedirs(net_dir("workers"), exist_ok=True)
            st = {"seen": time.time(), "caps": body.get("caps") or {}, "paused": bool(body.get("paused")),
                  "busy": bool(body.get("busy")), "own": str(body.get("own") or "")[:80],
                  "version": body.get("version", ""), "addr": self.client_address[0]}
            _write(net_dir("workers", f"{wid}.json"), st)
            return self._send(200, {"ok": True, "worker": wid, "code": code_version(), "poll": 20})
        if self.path == "/v1/claim":
            return self._send(200, {"lease": claim(wid)})
        parts = self.path.strip("/").split("/")
        if len(parts) == 4 and parts[:2] == ["v1", "lease"]:
            d = net_dir("leases", parts[2])
            lease = _read(os.path.join(d, "lease.json"))
            if not lease or lease.get("worker") != wid:
                return self._send(404, {"error": "нет такой задачи", "cancel": True})
            if parts[3] == "progress":
                _write(os.path.join(d, "progress.json"), {"at": time.time(), "session": body.get("session", "")})
                return self._send(200, {"cancel": lease.get("status") == "closed"})
            if parts[3] == "result":
                _write(os.path.join(d, "result.json"), {"res": body.get("res") or {}, "patch": body.get("patch", "")})
                return self._send(200, {"ok": True})
        return self._send(404, {"error": "нет такого адреса"})


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = False


def serve(port: int | None = None, host: str = "127.0.0.1") -> None:
    port = port or int(config().get("local_port") or LOCAL_PORT)
    Server((host, port), Handler).serve_forever()


def up(port: int | None = None) -> bool:
    import urllib.error
    import urllib.request
    port = port or int(config().get("local_port") or LOCAL_PORT)
    try:
        urllib.request.urlopen(f"http://127.0.0.1:{port}/v1/code", timeout=3)
    except urllib.error.HTTPError as ex:
        return ex.code == 401                      # the service answers (and wants a token): it is up
    except Exception:                               # noqa: BLE001
        return False
    return True


def tailnet_address(ip: bool = False) -> str:
    """This computer's name in the tailnet (MagicDNS) or its 100.x address; `ip` — the address first: a colleague
    reaches this computer through Tailscale «Share node» from his own tailnet, where the address stays the same."""
    try:
        out = subprocess.run(["tailscale", "status", "--json"], capture_output=True, timeout=20,
                             creationflags=conf.NO_WINDOW).stdout
        me = json.loads(out.decode("utf-8")).get("Self") or {}
        name, addr = (me.get("DNSName") or "").rstrip("."), (me.get("TailscaleIPs") or [""])[0]
        return (addr or name) if ip else (name or addr)
    except Exception:                               # noqa: BLE001
        return ""


# ---- invitations ----------------------------------------------------------------------------------------------------
BOOTSTRAP = os.path.join(os.path.dirname(os.path.abspath(__file__)), "worker-bootstrap.ps1")


def oneliner(payload: str) -> str:
    """The invitation as one PowerShell line for a clean Windows (owner, 1.12.2026: «Установка одним
    PowerShell-однострочником на чистую Windows»): it asks once for admin rights and runs worker-bootstrap.ps1 with
    the invitation — Tailscale and its login, the owner's shared computer, then the master's fresh installer. The
    script travels as base64 of UTF-8 (no quoting or code-page trouble with Russian text) and the whole line stays
    under 4000 characters, one chat message."""
    with open(BOOTSTRAP, encoding="utf-8") as f:
        body = "".join(line for line in f if not line.lstrip().startswith("#"))
    script = f"$env:JARVIS_INVITE = '{payload}'\n" + body
    b64 = base64.b64encode(script.encode("utf-8")).decode("ascii")
    return (f"$s=[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{b64}'));"
            "Start-Process powershell -Verb RunAs -ArgumentList ('-NoProfile -ExecutionPolicy Bypass -NoExit "
            "-EncodedCommand '+[Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($s)))")


def invite(name: str, owner: str = "owner", projects="*", tailscale_key: str = "", out_dir: str = "",
           share: str = "") -> str:
    """A new worker: its token, its projects, and a one-click installer (.cmd) with the invitation inside; next to
    it, the same invitation as one PowerShell line (.txt, oneliner). `share` — the Tailscale «Share node» link of
    this computer for someone outside the owner's tailnet: the line opens it after his Tailscale login."""
    cfg = config()
    wid = "".join(ch for ch in name.lower() if ch.isalnum() or ch in "-_")[:32] or "worker"
    if wid in (cfg.get("workers") or {}):
        wid = f"{wid}-{uuid.uuid4().hex[:4]}"
    token = secrets.token_urlsafe(32)
    cfg.setdefault("workers", {})[wid] = {"name": name, "owner": owner, "projects": projects,
                                          "token_sha": _sha(token), "created": conf.now()}
    save_config(cfg)
    master = f"http://{tailnet_address(ip=bool(share)) or 'localhost'}:{int(cfg.get('port') or PORT)}"
    inv = {"master": master, "token": token, "worker": wid, "name": name, "tailscale_key": tailscale_key,
           "share": share}
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "worker-setup.ps1"), encoding="utf-8") as f:
        ps = f.read()
    payload = base64.b64encode(json.dumps(inv).encode("utf-8")).decode("ascii")
    out_dir = out_dir or os.path.join(conf.PROFILE, "network", "invites")
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, f"JARVIS-Worker-{wid}.cmd")
    # The whole installer is this one file: a cmd part (ASCII: cmd.exe reads it in the console's code page) that
    # asks once for admin rights and hands the rest of the same file — the PowerShell part after the marker — to
    # PowerShell (a script in one command line would hit cmd's 8191-character limit).
    head = ("@echo off\r\n"
            "rem JARVIS Network worker installer: double-click, allow admin rights, done.\r\n"
            f"set JARVIS_INVITE={payload}\r\n"
            "net session >nul 2>&1 || (powershell -NoProfile -Command \"Start-Process -Verb RunAs -FilePath '%~f0'\" & exit /b)\r\n"
            "powershell -NoProfile -ExecutionPolicy Bypass -Command \"$s = Get-Content -LiteralPath '%~f0' -Raw "
            "-Encoding UTF8; Invoke-Expression ($s.Substring($s.LastIndexOf('#JARVIS-PS1#') + 12))\"\r\n"
            "pause\r\nexit /b\r\n#JARVIS-PS1#\r\n")
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(head + ps.replace("\r\n", "\n").replace("\n", "\r\n"))
    with open(path[:-4] + ".txt", "w", encoding="utf-8") as f:
        f.write(oneliner(payload) + "\n")
    return path


def status_lines() -> list:
    out = []
    for wid, w in (config().get("workers") or {}).items():
        st = state(wid)
        seen = int(time.time() - float(st.get("seen", 0))) if st else None
        caps = st.get("caps") or {}
        mark = ("на паузе" if st.get("paused") else "на связи, выполняет задачу" if st.get("busy") else
                f"на связи, занят своим проектом {st['own']}" if st.get("own") else "на связи") \
            if seen is not None and seen < ONLINE_SECS else \
            ("не подключался" if seen is None else f"не на связи {seen // 60} мин")
        out.append(f"{wid} ({w.get('name')}, {w.get('owner')}): {mark}; модели {', '.join(caps.get('models') or [])}; "
                   f"{caps.get('cpu', '?')} ядер, {caps.get('ram_gb', '?')} ГБ, {caps.get('gpu') or 'без GPU'}; "
                   f"проекты {w.get('projects')}")
    return out
