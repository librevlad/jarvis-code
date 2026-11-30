"""Git for the orchestrator: an integration branch, one worktree per attempt, facts about a change, merge, revert.

The owner's checkout (the project folder) is never switched or written to except by `accept` (merge into main on
his word or in the "auto" mode). Executors work in worktrees under the profile; accepted work lands on the
integration branch through its own worktree.
"""
from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess

from . import conf

IDENT = ["-c", "user.name=JARVIS Code", "-c", "user.email=jarvis-code@localhost", "-c", "core.autocrlf=false",
         "-c", "core.longpaths=true"]
EXCLUDES = (".jc/", "__pycache__/", ".pytest_cache/", "*.pyc")


class GitError(RuntimeError):
    pass


def git(args, cwd: str, check: bool = True, timeout: int = 180) -> str:
    p = subprocess.run(["git", *IDENT, *args], cwd=cwd, capture_output=True, timeout=timeout,
                       creationflags=conf.NO_WINDOW)
    out = p.stdout.decode("utf-8", "replace")
    if check and p.returncode:
        err = p.stderr.decode("utf-8", "replace").strip() or out.strip()
        raise GitError(f"git {' '.join(args)}: {err[-800:]}")
    return out


def head(cwd: str) -> str:
    return git(["rev-parse", "HEAD"], cwd).strip()


def branch_exists(repo: str, branch: str) -> bool:
    return bool(git(["branch", "--list", branch], repo).strip())


def is_repo(path: str) -> bool:
    try:
        return git(["rev-parse", "--is-inside-work-tree"], path, check=True).strip() == "true"
    except (GitError, OSError):
        return False


def ensure_excludes(repo: str) -> None:
    common = git(["rev-parse", "--git-common-dir"], repo).strip()
    if not os.path.isabs(common):
        common = os.path.join(repo, common)
    path = os.path.join(common, "info", "exclude")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    try:
        with open(path, encoding="utf-8") as f:
            have = f.read()
    except OSError:
        have = ""
    missing = [e for e in EXCLUDES if e not in have.splitlines()]
    if missing:
        with open(path, "a", encoding="utf-8", newline="\n") as f:
            f.write(("" if have.endswith("\n") or not have else "\n") + "\n".join(missing) + "\n")


def _rmtree(path: str) -> None:
    def onerror(func, p, _):
        try:
            os.chmod(p, stat.S_IWRITE)
            func(p)
        except OSError:
            pass
    if os.path.exists(path):
        shutil.rmtree(path, onerror=onerror)


def remove_worktree(repo: str, path: str) -> None:
    if os.path.exists(path):
        git(["worktree", "remove", "--force", path], repo, check=False)
        _rmtree(path)
    git(["worktree", "prune"], repo, check=False)


def ensure_integration(repo: str, base: str, integration: str, wt_root: str) -> str:
    """The integration branch and its worktree, created from `base` the first time."""
    ensure_excludes(repo)
    if not branch_exists(repo, integration):
        git(["branch", integration, base], repo)
    path = os.path.join(wt_root, "_integration")
    if os.path.isdir(path) and is_repo(path):
        current = git(["rev-parse", "--abbrev-ref", "HEAD"], path).strip()
        if current == integration:
            git(["reset", "--hard", "HEAD"], path, check=False)        # a crash mid-merge leaves it dirty
            git(["clean", "-fd"], path, check=False)
            return path
    remove_worktree(repo, path)
    os.makedirs(wt_root, exist_ok=True)
    git(["worktree", "add", path, integration], repo)
    return path


def sync_with_base(integ_wt: str, base: str) -> str:
    """Bring the owner's new commits on `base` into the integration branch before work starts: otherwise attempts
    are built on stale code and `accept` can no longer fast-forward. A conflict stops everything untouched."""
    behind = subprocess.run(["git", "merge-base", "--is-ancestor", base, "HEAD"], cwd=integ_wt, capture_output=True,
                            timeout=60, creationflags=conf.NO_WINDOW)
    if behind.returncode == 0:
        return ""                                          # nothing new on base
    out = subprocess.run(["git", *IDENT, "merge", "--no-edit", "-m", f"jc: обновлено из {base}", base], cwd=integ_wt,
                         capture_output=True, timeout=180, creationflags=conf.NO_WINDOW)
    if out.returncode:
        git(["merge", "--abort"], integ_wt, check=False)
        raise GitError(f"ветка интеграции не сливается с {base}: " + (out.stdout + out.stderr).decode("utf-8", "replace")[-500:])
    return head(integ_wt)


def new_worktree(repo: str, integration: str, path: str, branch: str) -> str:
    """A fresh worktree on a new branch from the integration head; returns the base commit."""
    remove_worktree(repo, path)
    if branch_exists(repo, branch):
        git(["branch", "-D", branch], repo)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    git(["worktree", "add", "-b", branch, path, integration], repo)
    return head(path)


def commit_all(wt: str, message: str) -> bool:
    """The orchestrator commits what the executor left; the executor's own commits are kept as they are."""
    git(["add", "-A"], wt)
    if not git(["status", "--porcelain"], wt).strip():
        return False
    git(["commit", "-q", "--no-verify", "-m", message], wt)
    return True


def changes(wt: str, base: str) -> dict:
    """Facts about the change base..HEAD: files with status, line counts, added lines per file."""
    files, added_lines = [], {}
    for line in git(["diff", "--name-status", "-M", base, "HEAD"], wt).splitlines():
        parts = line.split("\t")
        if len(parts) >= 2:
            status = parts[0][:1]
            for p in parts[1:]:
                files.append({"status": status, "path": p.replace("\\", "/")})
    lines = 0
    for line in git(["diff", "--numstat", "-M", base, "HEAD"], wt).splitlines():
        parts = line.split("\t")
        if len(parts) >= 3:
            for n in parts[:2]:
                lines += int(n) if n.isdigit() else 0
    current = None
    for line in git(["diff", "-U0", "--no-color", base, "HEAD"], wt).splitlines():
        if line.startswith("+++ "):
            current = line[6:] if line.startswith("+++ b/") else None
        elif line.startswith("+") and not line.startswith("+++") and current:
            added_lines.setdefault(current, []).append(line[1:])
    uniq, seen = [], set()
    for f in files:
        if f["path"] not in seen:
            seen.add(f["path"])
            uniq.append(f)
    return {"files": uniq, "lines": lines, "added": added_lines}


def porcelain(repo: str) -> str:
    """What the owner's checkout looks like (tracked and untracked), to notice writes outside the worktree."""
    return git(["status", "--porcelain", "--untracked-files=normal"], repo, check=False)


def merge(integ_wt: str, branch: str, message: str) -> tuple:
    out = subprocess.run(["git", *IDENT, "merge", "--no-ff", "-m", message, branch], cwd=integ_wt,
                         capture_output=True, timeout=180, creationflags=conf.NO_WINDOW)
    if out.returncode:
        git(["merge", "--abort"], integ_wt, check=False)
        return False, (out.stdout + out.stderr).decode("utf-8", "replace")[-800:]
    return True, head(integ_wt)


def revert_last_merge(integ_wt: str, message: str) -> str:
    git(["revert", "-m", "1", "--no-edit", "HEAD"], integ_wt)
    git(["commit", "--amend", "-q", "-m", message], integ_wt)
    return head(integ_wt)


def merged_keys(integ_wt: str) -> set:
    """Task keys accepted on the integration branch, read from the merge messages ("jc: принято <key>")."""
    keys = set()
    for line in git(["log", "--reverse", "--format=%s"], integ_wt, check=False).splitlines():
        m = re.match(r"jc: (принято|откат) (\S+)", line)
        if m:
            (keys.add if m.group(1) == "принято" else keys.discard)(m.group(2))
    return keys


def accept_to_main(repo: str, base: str, integration: str, shared: bool = False) -> str:
    """Fast-forward the owner's base branch to the integration branch.

    His own project: refuses while his checkout has uncommitted edits. A shared repository (other sessions keep
    uncommitted work there all the time, local-ai): those edits are not ours to judge — git's fast-forward itself
    stops, without touching anything, if it would overwrite one of them."""
    current = git(["rev-parse", "--abbrev-ref", "HEAD"], repo).strip()
    if current != base:
        raise GitError(f"в папке проекта открыта ветка {current}, а не {base}: переключите сами")
    dirty = [l for l in git(["status", "--porcelain", "--untracked-files=no"], repo).splitlines() if l.strip()]
    if dirty and not shared:
        raise GitError("в папке проекта есть несохранённые правки: сначала закоммитьте или уберите их")
    try:
        git(["merge", "--ff-only", integration], repo)
    except GitError as ex:
        raise GitError("слияние остановлено, ничего не изменено: " + str(ex)[-500:]) from None
    return head(repo)
