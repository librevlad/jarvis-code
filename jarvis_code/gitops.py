"""Git for the orchestrator: an integration branch, one worktree per attempt, facts about a change, merge, revert.

The owner's checkout (the project folder) is never switched or written to except by `accept` (merge into main on
his word or in the "auto" mode). Executors work in worktrees under the profile; accepted work lands on the
integration branch through its own worktree.
"""
from __future__ import annotations

import contextlib
import os
import re
import shutil
import stat
import subprocess
import time

from . import conf

IDENT = ["-c", "user.name=JARVIS Code", "-c", "user.email=jarvis-code@localhost", "-c", "core.autocrlf=false",
         "-c", "core.longpaths=true", "-c", "core.quotePath=false"]   # Cyrillic paths stay readable in git output
EXCLUDES = (".jc/", "__pycache__/", ".pytest_cache/", "*.pyc")


class GitError(RuntimeError):
    pass


class Locked(RuntimeError):
    """The project (or its integration branch) is held by another live process. orchestrator.Locked is this class."""


INTEG_WAIT = 120


@contextlib.contextmanager
def _lock_guard(path, deadline, name):
    """Serialize lock-file inspection and mutation using an OS-released guard."""
    # Keep this file permanently: unlinking an OS-locked inode can split the guard.
    fd = os.open(path + ".guard", os.O_CREAT | os.O_RDWR, 0o600)
    acquired = False
    try:
        if os.name == "nt":
            import msvcrt
            def acquire():
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            def release():
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            def acquire():
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            def release():
                fcntl.flock(fd, fcntl.LOCK_UN)
        while True:
            try:
                acquire()
                acquired = True
                break
            except OSError:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise Locked(f"ветку интеграции {name}: истекло время ожидания служебного замка")
                time.sleep(min(0.05, left))
        yield
    finally:
        try:
            if acquired:
                release()
        finally:
            os.close(fd)


@contextlib.contextmanager
def integration_lock(name: str, timeout: float = 120):
    from . import procs
    os.makedirs(conf.LOCK_DIR, exist_ok=True)
    path = os.path.join(conf.LOCK_DIR, f"{name}.integ.lock")
    owner = os.getpid()
    deadline = time.monotonic() + timeout
    while True:
        with _lock_guard(path, deadline, name):
            try:
                fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                pid = None
                try:
                    with open(path, encoding="utf-8") as f:
                        pid = int(f.read().strip())
                    if pid > 0 and pid != owner and not procs.pid_alive(pid):
                        os.remove(path)
                        continue
                except (OSError, ValueError):
                    pass
            else:
                try:
                    try:
                        os.write(fd, str(owner).encode())
                        identity = os.fstat(fd)
                    finally:
                        os.close(fd)
                except BaseException:
                    os.remove(path)
                    raise
                break
        left = deadline - time.monotonic()
        if left <= 0:
            raise Locked(f"ветку интеграции {name} держит процесс {pid or 'неизвестный'}: истекло время ожидания")
        time.sleep(min(0.5, left))
    try:
        yield path
    finally:
        with _lock_guard(path, time.monotonic() + INTEG_WAIT, name):
            try:
                with open(path, encoding="utf-8") as f:
                    current = os.fstat(f.fileno())
                    ours = f.read().strip() == str(owner)
                if ours and (current.st_dev, current.st_ino) == (identity.st_dev, identity.st_ino):
                    os.remove(path)
            except FileNotFoundError:
                pass


def integ_lock(name: str, wait: int | None = None):
    return integration_lock(name, INTEG_WAIT if wait is None else wait)


OWN = [x for i, x in enumerate(IDENT) if "core.autocrlf" not in x and not (x == "-c" and "core.autocrlf" in IDENT[i + 1])]


def git_raw(args, cwd: str, check: bool = True, timeout: int = 180, own: bool = False) -> bytes:
    """`own`: the owner's checkout keeps its own line-ending setting. Forcing autocrlf=false there made a clone
    with autocrlf=true (CRLF files) look edited whenever git re-read the files (30.11: a promotion refused)."""
    p = subprocess.run(["git", *(OWN if own else IDENT), *args], cwd=cwd, capture_output=True, timeout=timeout,
                       creationflags=conf.NO_WINDOW)
    if check and p.returncode:
        err = p.stderr.decode("utf-8", "replace").strip() or p.stdout.decode("utf-8", "replace").strip()
        raise GitError(f"git {' '.join(args)}: {err[-800:]}")
    return p.stdout


def git(args, cwd: str, check: bool = True, timeout: int = 180, own: bool = False) -> str:
    return git_raw(args, cwd, check, timeout, own).decode("utf-8", "replace")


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


KEEP_CRLF = (".bat", ".cmd")          # new files of these kinds keep the Windows endings they were written with


def normalize_eol(wt: str, base: str) -> list:
    """Give every file the executor touched back the line endings it had at `base`.

    Executors on Windows sometimes write a whole file with CRLF where the repository keeps LF: every line then
    shows as changed, the size limit rejects a small change, and the history fills with ending flips (30.11.2026:
    swarm/smart, 1653 changed lines for a 195-line change). A file that had LF at `base` gets LF back; a new
    file gets LF (git's default here), except .bat/.cmd; a file that already had CRLF at `base`, a binary file and
    a deleted one are left alone. Returns the paths it fixed."""
    names = git_raw(["diff", "--name-only", "-z", "--no-renames", base], wt).split(b"\0")
    names += git_raw(["ls-files", "--others", "--exclude-standard", "-z"], wt).split(b"\0")
    fixed = []
    for raw in dict.fromkeys(n for n in names if n):
        path = raw.decode("utf-8", "surrogateescape")
        full = os.path.join(wt, *path.split("/"))
        if not os.path.isfile(full):
            continue
        with open(full, "rb") as f:
            data = f.read()
        if b"\r\n" not in data or b"\0" in data:
            continue
        had = subprocess.run(["git", *IDENT, "cat-file", "blob", f"{base}:{path}"], cwd=wt, capture_output=True,
                             timeout=60, creationflags=conf.NO_WINDOW)
        if had.returncode == 0:
            if b"\r\n" in had.stdout:
                continue                                    # the file had CRLF before: its endings are its own
        elif path.lower().endswith(KEEP_CRLF):
            continue
        with open(full, "wb") as f:
            f.write(data.replace(b"\r\n", b"\n"))
        fixed.append(path)
    return fixed


def commit_all(wt: str, message: str) -> bool:
    """The orchestrator commits what the executor left; the executor's own commits are kept as they are."""
    git(["add", "-A"], wt)
    if not git(["status", "--porcelain"], wt).strip():
        return False
    git(["commit", "-q", "--no-verify", "-m", message], wt)
    return True


def _tree_paths(wt: str, rev: str) -> set:
    """The files present in a revision, used to tell a missing file from an empty one."""
    return {p.decode("utf-8", "surrogateescape") for p in
            git_raw(["ls-tree", "-r", "-z", "--name-only", rev], wt).split(b"\0") if p}


def _blob(wt: str, rev: str, path: str, present: set) -> str | None:
    """Full text of rev:path; None only when the path is absent. A failed read raises GitError."""
    if path not in present:
        return None
    return git_raw(["show", f"{rev}:{path}"], wt).decode("utf-8", "surrogateescape")


def changes(wt: str, base: str) -> dict:
    """Facts about the change base..HEAD: files with status, line counts, added lines per file and the full
    text of every changed file in both revisions ("content": path -> {"base": ..., "head": ...}, where None
    means the file did not exist there, as opposed to an empty text)."""
    files, added_lines = [], {}
    # -z: paths arrive as raw bytes, exactly as git stores them, whatever core.quotePath or the path contains
    parts = git_raw(["diff", "--name-status", "-z", "-M", base, "HEAD"], wt).split(b"\0")
    i = 0
    while i < len(parts) - 1:
        status = parts[i].decode("utf-8", "surrogateescape")[:1]
        i += 1
        for _ in range(2 if status in ("R", "C") else 1):     # rename/copy: old and new paths
            if i >= len(parts) - 1:
                break
            p = parts[i].decode("utf-8", "surrogateescape").replace("\\", "/")
            if p:
                files.append({"status": status, "path": p})
            i += 1
    lines = 0
    for rec in git_raw(["diff", "--numstat", "-z", "-M", base, "HEAD"], wt).split(b"\0"):
        nums = rec.split(b"\t")
        if len(nums) >= 3:
            for n in nums[:2]:
                s = n.decode("ascii", "replace")
                lines += int(s) if s.isdigit() else 0
    current = None
    for line in git(["diff", "-U0", "--no-color", base, "HEAD"], wt).splitlines():
        if line.startswith("+++ "):
            # git adds a TAB after paths with spaces in the +++ header
            current = line[6:].rstrip("\t") if line.startswith("+++ b/") else None
        elif line.startswith("+") and not line.startswith("+++") and current:
            added_lines.setdefault(current, []).append(line[1:])
    uniq, seen = [], set()
    for f in files:
        if f["path"] not in seen:
            seen.add(f["path"])
            uniq.append(f)
    base_tree, head_tree = _tree_paths(wt, base), _tree_paths(wt, "HEAD")
    content = {f["path"]: {"base": _blob(wt, base, f["path"], base_tree),
                           "head": _blob(wt, "HEAD", f["path"], head_tree)} for f in uniq}
    return {"files": uniq, "lines": lines, "added": added_lines, "content": content}


def porcelain(repo: str) -> str:
    """What the owner's checkout looks like (tracked and untracked), to notice writes outside the worktree."""
    return git(["status", "--porcelain", "--untracked-files=normal"], repo, check=False, own=True)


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
        # a key never has a colon (project.KEY_RE): "jc: откат add: после слияния…" is the key "add", not "add:" —
        # before 30.11 the colon was taken in and a reverted task still counted as merged after a crash
        m = re.match(r"jc: (принято|откат) ([^\s:]+)", line)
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
    dirty = [l for l in git(["status", "--porcelain", "--untracked-files=no"], repo, own=True).splitlines() if l.strip()]
    if dirty and not shared:
        raise GitError("в папке проекта есть несохранённые правки: сначала закоммитьте или уберите их: "
                       + "; ".join(dirty[:5]))
    try:
        git(["merge", "--ff-only", integration], repo, own=True)
    except GitError as ex:
        raise GitError("слияние остановлено, ничего не изменено: " + str(ex)[-500:]) from None
    return head(repo)
