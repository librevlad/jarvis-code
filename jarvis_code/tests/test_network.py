"""JARVIS Network: the master's service and a worker talk over real HTTP and real git; executors are fakes."""
import base64
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from jarvis_code import conf, db, gitops, network, orchestrator, project, worker  # noqa: E402
from jarvis_code.tests.test_jarvis_code import ACCEPT, ADD, GOOD_ADD, env, make  # noqa: E402,F401


@pytest.fixture
def net(env, monkeypatch, tmp_path):
    """A master service on a free port, one invited worker with its own folder (JC_HOME of the worker)."""
    con, tmp = env
    monkeypatch.setattr(network, "tailnet_address", lambda ip=False: "127.0.0.1")
    srv = network.Server(("127.0.0.1", 0), network.Handler)
    port = srv.server_address[1]
    network.save_config({"port": port, "workers": {}})
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    path = network.invite("Домашний ПК", owner="family", projects=["demo"], out_dir=str(tmp_path / "inv"))
    text = Path(path).read_bytes().decode("utf-8")
    inv = json.loads(base64.b64decode(text.split("set JARVIS_INVITE=")[1].split("\r\n")[0]))
    wid, token = inv["worker"], inv["token"]
    whome = tmp_path / "worker"
    (whome / "kit").mkdir(parents=True)
    (whome / "kit" / "current.txt").write_text(network.code_version(), encoding="utf-8")
    (whome / "worker.json").write_text("﻿" + json.dumps({"name": "Домашний ПК", "models": ["m1", "m2"], "masters": [
        {"url": f"http://127.0.0.1:{port}", "token": token, "worker": wid}]}), encoding="utf-8")   # with a BOM
    yield con, tmp, wid, whome, path
    srv.shutdown()


def as_worker(monkeypatch, whome):
    monkeypatch.setattr(conf, "HOME", str(whome))


def worker_loop(stop, executor, rounds):
    rest = {}
    while not stop.is_set():
        rounds.append(worker.one_round(rest, executor))
        time.sleep(0.3)


def test_a_worker_executes_a_slot_attempt_and_the_master_accepts_it(net, monkeypatch):
    con, tmp, wid, whome, _ = net
    p = make(con, tmp, [ADD])
    seen = []

    def fake(wt, message, model, title, timeout, on_session=None, e=None, agent=None):
        seen.append((Path(wt, ".jc", "TASK.md").read_text(encoding="utf-8"), model, agent))
        assert Path(wt, "tests", "acceptance", "test_add.py").exists()          # the project tree at the base
        on_session("ses_w")
        Path(wt, "calc.py").write_text(GOOD_ADD, encoding="utf-8")
        return {"session": "ses_w", "text": "СДЕЛАНО: add", "tools": ["write"], "tokens": 42, "rc": 0, "error": "",
                "timed_out": False, "finished": True, "secs": 1.0, "quota": False}
    as_worker(monkeypatch, whome)
    stop, rounds = threading.Event(), []
    t = threading.Thread(target=worker_loop, args=(stop, fake, rounds), daemon=True)
    worker.one_round({}, fake)                                   # hello: the worker is on the line
    assert network.available(wid)
    t.start()
    try:
        summary = orchestrator.run(con, "demo", worker=wid, log=lambda *_: None)
    finally:
        stop.set()
        t.join(10)
    assert summary["all_accepted"]
    a = db.attempts(con, db.tasks(con, p["id"])[0]["id"])[-1]
    assert a["worker"] == wid and a["outcome"] == "accepted" and a["session"] == "ses_w" and a["tokens"] == 42
    assert "Задача add" in seen[0][0] and seen[0][2] == "build"
    integ = os.path.join(conf.WT_DIR, "demo", "_integration")
    assert Path(integ, "calc.py").read_text(encoding="utf-8").replace("\r\n", "\n") == GOOD_ADD
    st = network.state(wid)
    assert st["caps"]["cpu"] and st["caps"]["models"] == ["m1", "m2"]
    assert seen[0][1] == "m1"                                  # a model the worker said it has


def test_a_model_the_worker_does_not_have_is_never_sent(net, monkeypatch):
    con, tmp, wid, whome, _ = net
    as_worker(monkeypatch, whome)
    worker.one_round({}, None)                                 # hello: it has m1 and m2
    ex = network.remote(wid)
    res = ex(str(tmp), "m", "swarm/smart", "t", 60)
    assert res["quota"] and "нет модели swarm/smart" in res["error"]
    assert not os.listdir(network.net_dir("leases")) if os.path.isdir(network.net_dir("leases")) else True


def test_a_silent_worker_does_not_spend_the_attempt(net, monkeypatch):
    con, tmp, wid, whome, _ = net
    p = make(con, tmp, [ADD])
    monkeypatch.setattr(network, "CLAIM_WAIT", 1)
    as_worker(monkeypatch, whome)
    ex = network.remote(wid)
    wt = os.path.join(conf.WT_DIR, "x")
    gitops.git(["init", "-q", wt], str(tmp))
    Path(wt, "f.txt").write_text("1", encoding="utf-8")
    gitops.git(["add", "-A"], wt)
    gitops.git(["commit", "-q", "-m", "b"], wt)
    res = ex(wt, "m", "opencode/big-pickle", "t", 60)
    assert res["quota"] and "не взял" in res["error"]


def test_slots_take_independent_tasks_and_spare_each_other(env):
    """Two runs of one project (network slots): a task held by a live other run is not taken, nor one that shares
    its files; recovery after a crash does not touch the live run's attempt."""
    con, tmp = env
    other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        a = {"key": "a", "title": "a", "goal": "a", "files": ["a.py"], "accept": []}
        b = {"key": "b", "title": "b", "goal": "b", "files": ["a.py", "b.py"], "accept": []}
        c = {"key": "c", "title": "c", "goal": "c", "files": ["c.py"], "accept": []}
        p = make(con, tmp, [a, b, c], accept={})
        con.execute("update task set claim_pid=?, state='running' where key='a'", (other.pid,))
        aid = db.tasks(con, p["id"])[0]["id"]
        con.execute("insert into attempt(task_id, n, model, branch, worktree, base_commit, started, pid) values "
                    "(?,1,'m','jc/a-1','nowhere','x',?,?)", (aid, conf.now(), other.pid))
        t = orchestrator.next_task(con, p)
        assert t["key"] == "c"                              # a is held, b shares a.py with it
        assert db.task_row(con, t["id"])["claim_pid"] == os.getpid()
        assert orchestrator.next_task(con, p)["key"] == "c"         # its own claim stays its own
        orchestrator.recover(con, p, log=lambda *_: None)
        row = db.task_row(con, aid)
        assert row["state"] == "running"
        assert db.attempts(con, aid)[0]["finished"] is None          # the live slot's attempt is untouched
    finally:
        other.kill()
        other.wait()
    orchestrator.recover(con, p, log=lambda *_: None)                # its process is gone now
    assert db.task_row(con, aid)["state"] == "ready"
    assert db.attempts(con, aid)[0]["outcome"] == "interrupted"


def test_pause_is_one_file_and_updates_come_from_the_master(net, monkeypatch):
    con, tmp, wid, whome, _ = net
    as_worker(monkeypatch, whome)
    (whome / "PAUSE").write_text("", encoding="utf-8")
    assert worker.one_round({}, None) == "paused"
    assert network.state(wid)["paused"] and not network.available(wid)
    (whome / "PAUSE").unlink()
    (whome / "kit" / "current.txt").write_text("old", encoding="utf-8")
    assert worker.one_round({}, None) == "updated"
    ver = (whome / "kit" / "current.txt").read_text(encoding="utf-8")
    assert ver == network.code_version()
    assert (whome / "kit" / ver / "jarvis_code" / "__main__.py").exists()
    cfg = json.loads((whome / "opencode-jarvis-code.json").read_text(encoding="utf-8"))
    assert cfg["enabled_providers"] == ["opencode"] and "mcp" not in cfg
    assert not (whome / "kit" / ver / "money").exists()                 # only the kit, not the owner's repo


def test_the_invitation_is_one_file_and_its_powershell_parses(net, tmp_path):
    con, tmp, wid, whome, path = net
    raw = Path(path).read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")                            # no BOM: cmd.exe reads the first line
    head, _, ps = raw.decode("utf-8").partition("\r\n#JARVIS-PS1#\r\n")
    assert head.isascii() and "RunAs" in head and "LastIndexOf('#JARVIS-PS1#')" in head
    script = tmp_path / "setup.ps1"
    script.write_text(ps, encoding="utf-8-sig")
    out = subprocess.run(["powershell", "-NoProfile", "-Command",
                          "$e = $null; [System.Management.Automation.Language.Parser]::ParseFile("
                          f"'{script}', [ref]$null, [ref]$e) | Out-Null; $e.Count"], capture_output=True, text=True,
                         timeout=120)
    assert out.stdout.strip() == "0", out.stdout + out.stderr
    token = json.loads(base64.b64decode(head.split("set JARVIS_INVITE=")[1].split("\r\n")[0]))["token"]
    cfg = network.config()["workers"][wid]
    assert cfg["projects"] == ["demo"] and cfg["owner"] == "family"
    assert token not in json.dumps(network.config()) and cfg["token_sha"]           # only the hash stays here


def test_a_worker_gets_only_the_projects_files_the_task_needs(env, tmp_path):
    con, tmp = env
    wt = str(tmp_path / "proj")
    gitops.git(["init", "-q", wt], str(tmp_path))
    for rel in ("jarvis_code/a.py", "tests/test_a.py", "device/homepc.ps1", "money/plan.md", "CLAUDE.md"):
        Path(wt, *rel.split("/")).parent.mkdir(parents=True, exist_ok=True)
        Path(wt, *rel.split("/")).write_text("x", encoding="utf-8")
    Path(wt, "secret.env").write_text("KEY=1", encoding="utf-8")                  # untracked: never sent
    gitops.git(["add", "jarvis_code", "tests", "device", "money", "CLAUDE.md"], wt)
    gitops.git(["commit", "-q", "-m", "b"], wt)
    import io
    import zipfile
    names = lambda data: sorted(n for n in zipfile.ZipFile(io.BytesIO(data)).namelist() if not n.endswith("/"))
    assert names(network.tree_zip(wt, ["jarvis_code", "tests/test_a.py", "new_file.py"])) == \
        ["jarvis_code/a.py", "tests/test_a.py"]
    whole = names(network.tree_zip(wt, []))
    assert "secret.env" not in whole and "money/plan.md" in whole              # no network_paths: tracked tree


def test_an_invitation_is_revoked_at_once(net, monkeypatch):
    con, tmp, wid, whome, _ = net
    as_worker(monkeypatch, whome)
    worker.one_round({}, None)
    assert network.available(wid)
    ex = network.remote(wid)
    assert network.revoke(wid) and not network.revoke(wid)
    assert not network.available(wid)
    assert worker.one_round({}, None) == "revoked"                              # the token gets 401 now
    assert "отозвано" in (whome / "logs" / "worker.log").read_text(encoding="utf-8")


def test_a_worker_offers_its_free_zen_models_and_the_slot_uses_them(env, monkeypatch):
    out = ("opencode/beam-free\nopencode/big-pickle\nopencode/claude-paid-model\nopencode/deepseek-v4.1-flash-free\n"
           "noise line\nopencode/iceman-free\n")
    monkeypatch.setattr(worker, "_found", {"at": 0.0, "models": []})
    assert worker.discover(lambda: out) == ["opencode/beam-free", "opencode/big-pickle",
                                            "opencode/deepseek-v4.1-flash-free", "opencode/iceman-free"]
    con, tmp = env
    p = make(con, tmp, [ADD])
    used = []

    def device(wt, message, model, title, timeout, on_session=None, e=None, agent=None):
        used.append(model)
        return {"session": "", "text": "", "tools": [], "tokens": 0, "rc": 1, "error": "429 quota", "quota": True,
                "timed_out": False, "finished": False, "secs": 0.1}
    device.worker, device.models, device.extra_paths = "w", (lambda: ["m2", "zz-free"]), []
    cfg = conf.load_project_config(p["path"], p["name"])
    row = db.tasks(con, p["id"])[0]
    orchestrator.attempt(con, p, cfg, row, executor=device, log=lambda *_: None)
    orchestrator.attempt(con, p, cfg, db.task_row(con, row["id"]), executor=device, log=lambda *_: None)
    assert used == ["m2", "zz-free"]                         # the project's model it has, then its own free one
    con.execute("update task set models=? where id=?", (json.dumps(["m1"]), row["id"]))
    used.clear()
    orchestrator.attempt(con, p, cfg, db.task_row(con, row["id"]), executor=device, log=lambda *_: None)
    assert used == ["m1"]                                    # the owner's choice of brain is not widened


def test_an_old_invitation_installs_the_newest_installer(net):
    con, tmp, wid, whome, path = net
    import urllib.error
    import urllib.request
    port = network.config()["port"]
    text = Path(path).read_bytes().decode("utf-8")
    token = json.loads(base64.b64decode(text.split("set JARVIS_INVITE=")[1].split("\r\n")[0]))["token"]
    req = urllib.request.Request(f"http://127.0.0.1:{port}/v1/setup", headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=10) as r:
        served = r.read().decode("utf-8")
    assert served == Path(network.SETUP).read_text(encoding="utf-8")
    assert "JARVIS_SETUP_FRESH" in served                       # the invitation's copy hops to it once
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/v1/setup"), timeout=10)
    assert e.value.code == 401


def test_the_jarvis_window_invites_lists_and_revokes_without_claude(env, monkeypatch, tmp_path):
    from jarvis_code import mcp_server
    con, tmp = env
    monkeypatch.setattr(network, "tailnet_address", lambda ip=False: "127.0.0.1")
    names = {t["name"] for t in mcp_server.tool_list()}
    assert {"network_invite", "network_status", "network_revoke"} <= names
    out = mcp_server.call("network_invite", {"name": "ПК Пети", "projects": "demo", "owner": "colleague"}, str(tmp_path))
    path = out.split("установщик: ")[1].split("\n")[0]
    assert Path(path).exists() and path.endswith(".cmd")
    wid = next(iter(network.config()["workers"]))
    assert network.config()["workers"][wid]["projects"] == ["demo"]
    assert "не подключался" in mcp_server.call("network_status", {}, str(tmp_path))
    assert "отозвано" in mcp_server.call("network_revoke", {"worker": wid}, str(tmp_path))
    assert network.config()["workers"] == {}


def ps_parse_errors(path) -> str:
    out = subprocess.run(["powershell", "-NoProfile", "-Command",
                          "$e = $null; [System.Management.Automation.Language.Parser]::ParseFile("
                          f"'{path}', [ref]$null, [ref]$e) | Out-Null; $e.Count"], capture_output=True, text=True,
                         timeout=120)
    return out.stdout.strip() + out.stderr


def test_a_colleague_gets_his_own_jarvis_code_and_network_tasks_never_see_it(net, monkeypatch):
    """Owner, 1.12.2026: «У [коллеги] должен появиться собственный полноценный JARVIS Code, а не только воркер моей
    сети… Наши личные данные, проекты и ключи раздельны»: the window's config has his own agent and MCP server `jc`;
    the executors of the network's tasks run with the master's config as it came; his own work comes first."""
    con, tmp, wid, whome, _ = net
    as_worker(monkeypatch, whome)
    base = {"agents": {"jarvis": {"mode": "primary"}, "build": {}}, "enabled_providers": ["opencode"]}
    worker.write_config(base)                                   # an install before the launcher: no MCP server
    assert "mcp" not in json.loads((whome / "opencode-jarvis-code.json").read_text(encoding="utf-8"))
    (whome / "jc-python.cmd").write_text("@echo off\n", encoding="utf-8")
    worker.write_config(base)
    own = json.loads((whome / "opencode-jarvis-code.json").read_text(encoding="utf-8"))
    assert own["default_agent"] == "jarvis" and str(whome / "jc-python.cmd") in own["mcp"]["servers"]["jc"]["command"]
    assert json.loads((whome / worker.NETWORK_CONFIG).read_text(encoding="utf-8")) == base
    assert worker.lease_env("opencode/big-pickle")["OPENCODE_CONFIG"] == str(whome / worker.NETWORK_CONFIG)

    os.makedirs(conf.LOCK_DIR, exist_ok=True)
    for name in ("demo@other", "demo.integ"):                   # network slots and short locks are not his work
        Path(conf.LOCK_DIR, f"{name}.lock").write_text(str(os.getpid()), encoding="utf-8")
    assert worker.own_work() == ""
    Path(conf.LOCK_DIR, "mine.lock").write_text(str(os.getpid()), encoding="utf-8")

    def never(*a, **k):
        raise AssertionError("a network task while his own project runs")

    assert worker.one_round({}, never) == "own"
    assert network.state(wid)["own"] == "mine"
    assert any("занят своим проектом mine" in line for line in network.status_lines())
    Path(conf.LOCK_DIR, "mine.lock").unlink()
    assert worker.one_round({}, never) == "idle" and network.state(wid)["own"] == ""


def test_the_one_line_invitation_fits_a_chat_message_and_parses(env, monkeypatch, tmp_path):
    """Owner, 1.12.2026: «Установка одним PowerShell-однострочником на чистую Windows»: one line, under one chat
    message, ASCII (no code-page trouble), admin rights asked once; inside — the invitation with the owner's shared
    computer and its 100.x address (the same in the colleague's own tailnet) and the bootstrap PowerShell parses."""
    monkeypatch.setattr(network, "tailnet_address", lambda ip=False: "100.1.2.3" if ip else "laptop.tail1.ts.net")
    network.save_config({"port": 18400, "workers": {}})
    share = "https://login.tailscale.com/admin/invite/abc"
    path = network.invite("ПК коллеги", owner="colleague", projects=["demo"], out_dir=str(tmp_path), share=share)
    line = Path(path[:-4] + ".txt").read_text(encoding="utf-8").strip()
    assert "\n" not in line and line.isascii() and len(line) < 4000 and "-Verb RunAs" in line
    script = base64.b64decode(line.split("FromBase64String('")[1].split("'")[0]).decode("utf-8")
    inv = json.loads(base64.b64decode(script.split("$env:JARVIS_INVITE = '")[1].split("'")[0]))
    assert inv["master"] == "http://100.1.2.3:18400" and inv["share"] == share and inv["name"] == "ПК коллеги"
    assert "/v1/setup" in script and "Invoke-Expression" in script and "AuthURL" in script
    boot = tmp_path / "boot.ps1"
    boot.write_text(script, encoding="utf-8-sig")
    assert ps_parse_errors(boot) == "0"
    setup = tmp_path / "setup.ps1"
    setup.write_text(Path(network.SETUP).read_text(encoding="utf-8"), encoding="utf-8-sig")
    assert ps_parse_errors(setup) == "0"
    plain = network.invite("Домашний ПК", owner="family", projects=["demo"], out_dir=str(tmp_path))
    text = Path(plain).read_bytes().decode("utf-8")
    assert json.loads(base64.b64decode(text.split("set JARVIS_INVITE=")[1].split("\r\n")[0]))["master"] \
        == "http://laptop.tail1.ts.net:18400"                    # inside the owner's tailnet — the name, as before


def test_an_install_without_a_master_builds_its_config_from_the_repository(env, monkeypatch, tmp_path):
    """Owner, 1.12.2026: «напиши нормальный readme… чтобы даже моей маме было понятно как это установить»: an
    install from GitHub (install.ps1) has no master to take the config from — the repository's template is enough:
    the window's agent with window.md, only the free OpenCode Zen provider, no keys, no owner's hosts; the same
    own_config on top; the OpenCode version from the repository."""
    monkeypatch.setattr(conf, "HOME", str(tmp_path))
    base = worker.standalone_base()
    window = Path(worker.HERE, "window.md").read_text(encoding="utf-8").strip()
    assert base["agents"]["jarvis"]["system"] == window and base["enabled_providers"] == ["opencode"]
    text = json.dumps(base, ensure_ascii=False)
    for private in ("apiKey", "api_key", "homepc", "icg-micro", "local-ai", "exbla", "mcp"):
        assert private not in text, private
    (tmp_path / "jc-python.cmd").write_text("@echo off\n", encoding="utf-8")
    worker.write_config(base)
    own = json.loads((tmp_path / "opencode-jarvis-code.json").read_text(encoding="utf-8"))
    assert own["default_agent"] == "jarvis" and "jc" in own["mcp"]["servers"]
    assert network.opencode_version() == Path(worker.HERE, "opencode.version").read_text(encoding="utf-8").strip()
    install = Path(worker.HERE).parent / "install.ps1"
    assert "raw.githubusercontent.com" in install.read_text(encoding="utf-8")
    for script in (install, Path(network.SETUP)):
        copy = tmp_path / script.name
        copy.write_text(script.read_text(encoding="utf-8"), encoding="utf-8-sig")
        assert ps_parse_errors(copy) == "0", script.name


def test_a_second_invitation_adds_a_network_and_a_repeated_one_replaces_its_entry(env, monkeypatch, tmp_path):
    """One computer in several networks: the first invitation's master is asked first; a second network is added
    after it; the same master inviting again (a new key) replaces its old entry instead of doubling it."""
    monkeypatch.setattr(conf, "HOME", str(tmp_path))
    worker.join({"master": "http://100.1.1.1:18400", "token": "t1", "worker": "home", "name": "Домашний ПК"})
    worker.join({"master": "http://100.2.2.2:18400", "token": "t2", "worker": "pk-kollegi", "name": "Домашний ПК"})
    worker.join({"master": "http://100.1.1.1:18400", "token": "t3", "worker": "home-2", "name": "Домашний ПК"})
    masters = worker.settings()["masters"]
    assert [m["url"] for m in masters] == ["http://100.2.2.2:18400", "http://100.1.1.1:18400"]
    assert masters[1]["token"] == "t3" and masters[0]["token"] == "t2"
