"""Where things live and the defaults of a new project."""
from __future__ import annotations

import datetime as dt
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))         # this copy of the code
# JC_HOME: where the environment lives — OpenCode, the swarm venv, keys, the profile. The live JARVIS Code runs from
# the checkout it develops itself in (C:\work\jc-self) with the environment of C:\work\local-ai (autopilot.py).
HOME = os.environ.get("JC_HOME") or ROOT
# JC_PROFILE moves everything (database, worktrees, OpenCode's own data and its background server) elsewhere: tests
# and trial runs must not touch the owner's profile.
PROFILE = os.environ.get("JC_PROFILE") or os.path.join(HOME, "agent-data", "jarvis-code")
DB_PATH = os.path.join(PROFILE, "jarvis-code.db")
WT_DIR = os.path.join(PROFILE, "wt")
LOCK_DIR = os.path.join(PROFILE, "locks")
OPENCODE = os.path.join(HOME, "agent", "node_modules", "@opencode", "cli-windows-x64", "bin", "opencode.exe")
OC_CONFIG = os.path.join(HOME, "opencode-jarvis-code.json")
GLOBAL_RULES = os.path.join(HOME, "opencode-glm.AGENTS.md")
KEYS = os.path.join(os.path.expanduser("~"), ".secrets", "keys.env")
SWARM_KEY = os.path.join(HOME, "swarm-api-key.txt")
PW_TOKEN = os.path.join(HOME, "playwright-extension-token.txt")
VENV_PYTHON = os.path.join(HOME, "swarm", ".venv", "Scripts", "python.exe")
PROJECT_FILE = ".jarvis-code.json"
NO_WINDOW = 0x08000000 if os.name == "nt" else 0

# Executors by default, best first (RFC П7): Big Pickle (owner's choice for OpenCode, 27.11.2026), another free Zen
# model, then the swarm router's "smart" chain. The ladder moves along this list.
DEFAULT_MODELS = ["opencode/big-pickle", "opencode/deepseek-v4.1-flash-free", "swarm/smart"]
# Short names for the brain of a task (owner, 30.11.2026: "чтобы я мог выбирать для отдельных задач главным мозгом
# heretic 120b на modal", "и локальную abliterated модель тоже"). Full names (provider/model) work as they are.
MODEL_ALIASES = {
    "heretic": "modal/gpt-oss-120b", "heretic-modal": "modal/gpt-oss-120b", "modal": "modal/gpt-oss-120b",
    "heretic-local": "own/gpt-oss-120b-heretic",
    "abliterated": "own/qwen3-coder-30b-abliterated", "coder": "own/qwen3-coder-30b-abliterated",
    "abliterated-30b": "own/qwen3-30b-abliterated", "abliterated-4b": "own/qwen3-4b-abliterated",
    "big-pickle": "opencode/big-pickle", "deepseek": "opencode/deepseek-v4.1-flash-free", "smart": "swarm/smart",
}
MODAL_ACCOUNT = os.path.join(HOME, "modal", "account.json")
MODAL_KEY_DIR = HOME


def resolve_models(models) -> list:
    if isinstance(models, str):
        models = [m for m in models.replace(";", ",").split(",")]
    out = []
    for m in models or []:
        m = MODEL_ALIASES.get(str(m).strip().lower(), str(m).strip())
        if m and m not in out:
            out.append(m)
    return out


def modal_account() -> dict | None:
    """The owner's Modal account (modal/account.json, not in git), or None when it is not set up."""
    try:
        with open(MODAL_ACCOUNT, encoding="utf-8") as f:
            a = json.load(f)
    except (OSError, ValueError):
        return None
    if not a.get("url") and (not a.get("workspace") or a["workspace"].startswith("<")):
        return None
    a["url"] = (a.get("url") or f"https://{a['workspace']}--{a.get('app', 'top-uncensored-agent')}-"
                f"{a.get('function', 'serve')}.{a.get('region', 'us-east')}.modal.run").rstrip("/")
    return a


# The second opinion (В3): another provider than the executor's first — the router's "smart" chain, then Zen models.
DEFAULT_REVIEWERS = ["swarm/smart", "opencode/deepseek-v4.1-flash-free", "opencode/big-pickle"]
REVIEW_MODES = ("best_effort", "required", "off")   # best_effort: nobody answered — accepted, marked "без второго мнения"
DEFAULT_PROTECTED = ["AGENTS.md", PROJECT_FILE, "tests/acceptance/**", ".github/**", ".gitignore"]
# Journals may only be appended to: an explicit list in the project config replaces this, [] turns the check off.
DEFAULT_APPEND_ONLY = ["**/HANDOFF.md", "**/*.jsonl", "**/Отчёты*.md", "docs/journal/**"]
DEFAULT_LIMITS = {"files": 8, "lines": 400}            # a task may set its own in the plan ("limits")
DEFAULT_BUDGET = 4                                     # attempts per task, whatever the models
DEFAULT_PER_MODEL = 2                                  # attempts one model may spend on one task
DEFAULT_TIMEOUTS = {"executor": 1200, "test": 900, "build": 600, "review": 600}
MERGE_MODES = ("owner", "auto")      # owner, 30.11.2026: "по умолчанию по моему слову но и режим сама"


def now() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def find_pytest_python() -> str:
    """A Python that has pytest: the system 3.13 and the swarm venv do not (icg/README.md)."""
    for exe in (os.path.join(r"C:\work\jarvis", ".venv", "Scripts", "python.exe"), sys.executable):
        if os.path.exists(exe):
            import subprocess
            try:
                r = subprocess.run([exe, "-c", "import pytest"], capture_output=True, timeout=60,
                                   creationflags=NO_WINDOW)
                if r.returncode == 0:
                    return exe
            except (OSError, subprocess.TimeoutExpired):
                pass
    return "python"


def default_project_config() -> dict:
    py = find_pytest_python()
    test = (f'"{py}" -m pytest -q -p no:cacheprovider' if " " in py else f"{py} -m pytest -q -p no:cacheprovider")
    # guard_owner_checkout: a write into the owner's checkout rejects the attempt. Off for a shared repository
    # where other sessions edit the same folder at the same time (local-ai), or every attempt would be refused.
    return {"test": test, "build": [], "protected": list(DEFAULT_PROTECTED), "limits": dict(DEFAULT_LIMITS),
            "append_only": list(DEFAULT_APPEND_ONLY), "models": list(DEFAULT_MODELS),
            "timeouts": dict(DEFAULT_TIMEOUTS), "merge": "owner", "guard_owner_checkout": True,
            "review": "best_effort", "reviewers": list(DEFAULT_REVIEWERS)}


def profile_config_path(name: str) -> str:
    """Settings of a project that lives in someone else's repository are kept in the profile, not in that repo."""
    return os.path.join(PROFILE, "projects", f"{name}.json")


def load_project_config(path: str, name: str | None = None) -> dict:
    cfg = default_project_config()
    own = {}
    for candidate in ([os.path.join(path, PROJECT_FILE)] + ([profile_config_path(name)] if name else [])):
        try:
            with open(candidate, encoding="utf-8") as f:
                own.update(json.load(f))
        except (OSError, ValueError):
            pass
    for key, value in own.items():
        if isinstance(value, dict) and isinstance(cfg.get(key), dict):
            cfg[key] = {**cfg[key], **value}
        else:
            cfg[key] = value
    for p in DEFAULT_PROTECTED:                 # the project may add protected files, never remove these
        if p not in cfg["protected"]:
            cfg["protected"].append(p)
    if cfg.get("merge") not in MERGE_MODES:
        cfg["merge"] = "owner"
    if cfg.get("review") not in REVIEW_MODES:
        cfg["review"] = "best_effort"
    return cfg
