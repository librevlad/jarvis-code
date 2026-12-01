"""The queue and the memory of the orchestrator: projects, tasks, attempts, an append-only journal, model scores.

One SQLite file in WAL mode. Every state change of a task is a row in `event`; the journal cannot be edited or
deleted (triggers), so the history is the facts the program saw, never a model's retelling (RFC П1, lesson 1).
"""
from __future__ import annotations

import json
import os
import sqlite3

from . import conf

# Task states (RFC §7). Э0 uses ready → running → verifying → accepted | rework → ... | needs_owner.
STATES = ("draft", "ready", "running", "verifying", "accepted", "rework", "needs_owner", "waiting_quota", "cancelled")
ACTIVE = ("running", "verifying")
OPEN = ("ready", "rework", "waiting_quota")

SCHEMA = """
create table if not exists project(
    id integer primary key,
    name text unique not null,
    path text not null,
    created text not null,
    base text not null default 'main',
    integration text not null default 'jc/integration',
    paused integer not null default 0
);
create table if not exists task(
    id integer primary key,
    project_id integer not null references project(id),
    key text not null,
    title text not null,
    goal text not null,
    accept text not null default '[]',
    files text not null default '[]',
    depends text not null default '[]',
    allow_deps integer not null default 0,
    budget integer not null default 3,
    state text not null,
    why text not null default '',
    created text not null,
    updated text not null,
    unique(project_id, key)
);
create table if not exists attempt(
    id integer primary key,
    task_id integer not null references task(id),
    n integer not null,
    model text not null,
    branch text not null,
    worktree text not null,
    base_commit text not null,
    session text not null default '',
    started text not null,
    finished text,
    outcome text,
    signature text not null default '',
    gates text not null default '{}',
    feedback text not null default '',
    report text not null default '',
    tokens integer not null default 0,
    secs real not null default 0
);
create table if not exists event(
    id integer primary key,
    at text not null,
    project_id integer,
    task_id integer,
    attempt_id integer,
    kind text not null,
    data text not null default '{}'
);
create table if not exists model_stat(
    model text not null,
    role text not null,
    tries integer not null default 0,
    first_pass integer not null default 0,
    passed integer not null default 0,
    failed integer not null default 0,
    errors integer not null default 0,
    secs real not null default 0,
    primary key(model, role)
);
create trigger if not exists event_no_update before update on event begin
    select raise(abort, 'the journal is append-only');
end;
create trigger if not exists event_no_delete before delete on event begin
    select raise(abort, 'the journal is append-only');
end;
"""


# Columns added after the first version: (table, column, definition). `connect` adds what an older base lacks.
MIGRATIONS = [
    ("task", "per_model", "integer not null default 2"),      # attempts one model may spend on the task
    ("task", "limits", "text not null default '{}'"),         # the task's own frame: {"files": N, "lines": M}
    ("task", "critical", "integer not null default 0"),       # second opinion required, never best effort
    ("task", "replans", "integer not null default 0"),        # how many times the planner split this task
    ("task", "parent", "text not null default ''"),           # the task this one was split from
    ("task", "parent_goal", "text not null default ''"),      # the goal the whole endeavour started from (a split part)
    ("task", "models", "text not null default '[]'"),         # the task's own brains, instead of the project's
    # JARVIS Network: several runs (slots) of one project at once — who holds a task, who made an attempt
    ("task", "claim_pid", "integer not null default 0"),      # the run (process) that holds the task now
    ("attempt", "pid", "integer not null default 0"),         # the run that made the attempt: recovery spares live ones
    ("attempt", "worker", "text not null default ''"),        # the worker device that executed it ('' — this one)
    ("task", "kind", "TEXT NOT NULL DEFAULT 'feature'"),      # task type: feature, fix, refactor, test, docs, chore
    ("task", "lang", "TEXT NOT NULL DEFAULT ''"),             # dominant language inferred from files
    ("task", "allow_green", "integer not null default 0"),    # acceptance tests may pass on current code (refactor/rename)
    ("task", "prio", "integer not null default 0"),           # taken first, higher first (console: «Пульт», `first`)
    ("task", "mode", "TEXT NOT NULL DEFAULT ''"),             # task mode: '' inherits project mode
]


def _migrate(con) -> None:
    for table, column, definition in MIGRATIONS:
        have = {r["name"] for r in con.execute(f"pragma table_info({table})")}
        if column not in have:
            con.execute(f"alter table {table} add column {column} {definition}")


def connect(path: str | None = None) -> sqlite3.Connection:
    path = path or conf.DB_PATH
    os.makedirs(os.path.dirname(path), exist_ok=True)
    con = sqlite3.connect(path, timeout=30, isolation_level=None)      # autocommit; explicit transactions below
    con.row_factory = sqlite3.Row
    con.execute("pragma journal_mode=wal")
    con.execute("pragma foreign_keys=on")
    con.execute("pragma busy_timeout=30000")
    con.executescript(SCHEMA)
    _migrate(con)
    return con


def event(con, kind: str, project_id=None, task_id=None, attempt_id=None, **data) -> None:
    con.execute("insert into event(at, project_id, task_id, attempt_id, kind, data) values (?,?,?,?,?,?)",
                (conf.now(), project_id, task_id, attempt_id, kind, json.dumps(data, ensure_ascii=False)))


def project(con, name: str):
    return con.execute("select * from project where name=?", (name,)).fetchone()


def task_row(con, task_id: int):
    return con.execute("select * from task where id=?", (task_id,)).fetchone()


def tasks(con, project_id: int) -> list:
    return con.execute("select * from task where project_id=? order by id", (project_id,)).fetchall()


def set_state(con, task_id: int, state: str, why: str = "") -> None:
    if state not in STATES:
        raise ValueError(f"unknown state {state}")
    row = task_row(con, task_id)
    con.execute("update task set state=?, why=?, updated=? where id=?", (state, why, conf.now(), task_id))
    event(con, "state", row["project_id"], task_id, None, frm=row["state"], to=state, why=why)


def attempts(con, task_id: int) -> list:
    return con.execute("select * from attempt where task_id=? order by n", (task_id,)).fetchall()


def finished_attempts(con, task_id: int) -> list:
    """Attempts that count against the budget: an attempt cut by a crash is not the executor's failure."""
    return [a for a in attempts(con, task_id) if a["finished"] and a["outcome"] != "interrupted"]


def score(con, model: str, role: str, passed: bool, first: bool, error: bool, secs: float) -> None:
    con.execute("insert into model_stat(model, role) values (?,?) on conflict(model, role) do nothing", (model, role))
    con.execute("update model_stat set tries=tries+1, first_pass=first_pass+?, passed=passed+?, failed=failed+?, "
                "errors=errors+?, secs=secs+? where model=? and role=?",
                (int(passed and first), int(passed), int(not passed and not error), int(error), secs, model, role))


_ALLOWED_STAT_DIMS = ("model", "kind", "lang", "project")
_STAT_METRICS = ("attempts", "accepted", "first_try", "rejected_gates",
                 "rejected_review", "errors", "avg_min", "avg_tokens")


def model_stats(con, project=None, by=("model", "kind", "lang")) -> list:
    # Validate `by`: only known dimensions, no duplicates. Keep the given order.
    try:
        dims = list(by)
    except TypeError:
        raise ValueError("by must be an iterable of dimensions")
    if any(not isinstance(d, str) for d in dims):
        raise ValueError("by must contain dimension names as strings")
    if len(set(dims)) != len(dims):
        raise ValueError("by contains duplicate dimensions")
    for d in dims:
        if d not in _ALLOWED_STAT_DIMS:
            raise ValueError(f"unknown dimension in by: {d!r}")

    # Avoid a circular import at module load time: project imports db.
    from . import project as _project

    sql = ("select a.id as aid, a.task_id as task_id, a.n as n, a.model as model, "
           "a.outcome as outcome, a.signature as signature, a.secs as secs, "
           "a.tokens as tokens, a.finished as finished, "
           "t.kind as kind, t.lang as lang, t.files as files, "
           "p.name as project_name "
           "from attempt a join task t on t.id = a.task_id "
           "left join project p on p.id = t.project_id")
    params: list = []
    if project is not None:
        sql += " where p.name = ?"
        params.append(project)

    rows = con.execute(sql, params).fetchall()

    # Counted attempts: finished with a non-empty outcome, excluding interrupted/quota.
    counted = []
    for r in rows:
        if not r["finished"]:
            continue
        outcome = r["outcome"]
        if not outcome:
            continue
        if outcome in ("interrupted", "quota"):
            continue
        counted.append(r)

    # First counted attempt of each whole task, in (n, id) order.
    first_aid_by_task: dict = {}
    by_task: dict = {}
    for r in counted:
        by_task.setdefault(r["task_id"], []).append(r)
    for tid, atts in by_task.items():
        ordered = sorted(atts, key=lambda r: (r["n"], r["aid"]))
        first_aid_by_task[tid] = ordered[0]["aid"]

    groups: dict = {}
    for r in counted:
        lang = r["lang"]
        if not lang:
            lang = _project.lang_of(loads(r["files"], []))
        values = {
            "model": r["model"],
            "kind": r["kind"],
            "lang": lang,
            "project": r["project_name"],
        }
        key = tuple(values[d] for d in dims)
        g = groups.setdefault(key, {
            "attempts": 0, "accepted": 0, "first_try": 0,
            "rejected_gates": 0, "rejected_review": 0, "errors": 0,
            "_secs": 0.0, "_tokens": 0,
        })
        g["attempts"] += 1
        outcome = r["outcome"]
        if outcome == "accepted":
            g["accepted"] += 1
            if r["aid"] == first_aid_by_task.get(r["task_id"]):
                g["first_try"] += 1
        elif outcome == "rejected":
            sig = r["signature"] or ""
            if isinstance(sig, str) and sig.startswith("review"):
                g["rejected_review"] += 1
            else:
                g["rejected_gates"] += 1
        elif outcome == "executor_error":
            g["errors"] += 1
        g["_secs"] += r["secs"] or 0
        g["_tokens"] += r["tokens"] or 0

    result = []
    for key, g in groups.items():
        n = g["attempts"]
        row = {}
        for i, d in enumerate(dims):
            row[d] = key[i]
        row["attempts"] = n
        row["accepted"] = g["accepted"]
        row["first_try"] = g["first_try"]
        row["rejected_gates"] = g["rejected_gates"]
        row["rejected_review"] = g["rejected_review"]
        row["errors"] = g["errors"]
        row["avg_min"] = round((g["_secs"] / n) / 60, 1) if n else 0.0
        row["avg_tokens"] = (g["_tokens"] / n) if n else 0.0
        result.append(row)

    result.sort(key=lambda r: (-r["attempts"], tuple(r[d] for d in dims)))
    return result


def loads(text: str, default=None):
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return default
