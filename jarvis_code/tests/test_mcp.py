"""The window's tools (P0): the MCP handshake over stdio, the project of the current folder, the executor guard."""
import json
import os
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
from jarvis_code import conf, db, mcp_server, planner, project  # noqa: E402


@pytest.fixture
def env(tmp_path, monkeypatch):
    prof = tmp_path / "profile"
    for k, v in (("PROFILE", prof), ("DB_PATH", prof / "jc.db"), ("WT_DIR", prof / "wt"), ("LOCK_DIR", prof / "locks")):
        monkeypatch.setattr(conf, k, str(v))
    con = db.connect(str(prof / "jc.db"))
    project.create(con, "calc", "калькулятор", str(tmp_path / "calc"))
    con.close()
    return tmp_path


def rpc(method, params=None, mid=1):
    return {"jsonrpc": "2.0", "id": mid, "method": method, "params": params or {}}


def test_handshake_and_tool_list():
    init = mcp_server.handle(rpc("initialize", {"protocolVersion": "2024-11-05"}), ".")
    assert init["result"]["protocolVersion"] == "2024-11-05" and "tools" in init["result"]["capabilities"]
    assert mcp_server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}, ".") is None
    names = {t["name"] for t in mcp_server.handle(rpc("tools/list"), ".")["result"]["tools"]}
    assert {"status", "plan", "approve", "do", "run", "log", "accept", "brain", "retry", "init", "new"} <= names
    assert mcp_server.handle(rpc("nope"), ".")["error"]["code"] == -32601


def test_status_of_the_current_folder_and_unknown_folder(env):
    folder = str(env / "calc")
    res = mcp_server.handle(rpc("tools/call", {"name": "status", "arguments": {}}), folder)["result"]
    assert not res["isError"] and "проект calc" in res["content"][0]["text"]
    sub = os.path.join(folder, "tests")                          # a subfolder belongs to the project too
    assert "проект calc" in mcp_server.handle(rpc("tools/call", {"name": "status"}), sub)["result"]["content"][0]["text"]
    other = mcp_server.handle(rpc("tools/call", {"name": "status"}), str(env))["result"]
    assert other["isError"] and "jc_init" in other["content"][0]["text"]


def test_executor_worktree_cannot_orchestrate(env):
    wt = os.path.join(conf.WT_DIR, "calc", "x-1")
    os.makedirs(wt)
    res = mcp_server.handle(rpc("tools/call", {"name": "do", "arguments": {"request": "всё переписать"}}), wt)["result"]
    assert res["isError"] and "исполнителя" in res["content"][0]["text"]


def test_plan_tool_returns_a_draft_and_approve_starts_the_run(env, monkeypatch):
    plan = {"summary": "s", "acceptance_files": {"tests/acceptance/test_m.py": "from calc import mul\n\n\ndef test_m():\n"
                                                                             "    assert mul(2, 3) == 6\n"},
            "tasks": [{"key": "mul", "title": "умножение", "goal": "mul", "files": ["calc.py"], "new_files": ["calc.py"],
                       "accept": ["tests/acceptance/test_m.py"]}]}

    def asker(model, prompt, wt, timeout, e, system):
        if "критик" in prompt.lower() or system != planner.SYSTEM:
            return "ВЕРДИКТ: принять\nИСПРАВИТЬ:\nнет\nРИСКИ:\nнет"
        return "```json\n" + json.dumps(plan) + "\n```"

    monkeypatch.setattr(planner, "ask", asker)
    started = []
    monkeypatch.setattr(mcp_server, "start_run", lambda name: started.append(name) or f"запущена работа над {name}")
    folder = str(env / "calc")
    res = mcp_server.handle(rpc("tools/call", {"name": "plan", "arguments": {"request": "умножение", "brain": "heretic"}}),
                            folder)["result"]
    assert not res["isError"] and "mul" in res["content"][0]["text"] and "modal/gpt-oss-120b" in res["content"][0]["text"]
    assert not started
    res = mcp_server.handle(rpc("tools/call", {"name": "approve", "arguments": {}}), folder)["result"]
    assert not res["isError"] and started == ["calc"]
    con = db.connect()
    t = db.tasks(con, db.project(con, "calc")["id"])[0]
    assert json.loads(t["models"]) == ["modal/gpt-oss-120b"]
    con.close()


def test_server_speaks_json_lines_over_stdio(env):
    p = subprocess.run([sys.executable, "-m", "jarvis_code.mcp_server"], cwd=str(env / "calc"),
                       input=(json.dumps(rpc("initialize")) + "\n" + json.dumps(rpc("tools/list", mid=2)) + "\n").encode(),
                       capture_output=True, timeout=120,
                       env=dict(os.environ, PYTHONPATH=ROOT, JC_PROFILE=conf.PROFILE))
    replies = [json.loads(line) for line in p.stdout.decode("utf-8").splitlines() if line.strip()]
    assert [r["id"] for r in replies] == [1, 2] and replies[1]["result"]["tools"]


def test_stats_tool_invalid_by_raises_valueerror(env):
    import pytest
    cwd = str(env / "calc")
    with pytest.raises(ValueError, match="by"):
        mcp_server.call("stats", {"by": "bad"}, cwd)
