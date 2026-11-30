"""Child processes that die with the orchestrator, and a liveness check that does not kill.

On Windows `os.kill(pid, 0)` terminates the process, so liveness is asked through OpenProcess. Children (the
OpenCode client, tests) are put into a job object with "kill on close": if the orchestrator crashes, nothing it
started keeps writing into a worktree that recovery is about to remove (the device agent learned this with ssh).
"""
from __future__ import annotations

import ctypes
import os
import subprocess

_job = None


def _kernel32():
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateJobObjectW.restype = ctypes.c_void_p
    k.CreateJobObjectW.argtypes = (ctypes.c_void_p, ctypes.c_wchar_p)
    k.SetInformationJobObject.argtypes = (ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32)
    k.AssignProcessToJobObject.argtypes = (ctypes.c_void_p, ctypes.c_void_p)
    k.OpenProcess.restype = ctypes.c_void_p
    k.OpenProcess.argtypes = (ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32)
    k.GetExitCodeProcess.argtypes = (ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32))
    k.CloseHandle.argtypes = (ctypes.c_void_p,)
    return k


class _IoCounters(ctypes.Structure):
    _fields_ = [(n, ctypes.c_uint64) for n in ("r_ops", "w_ops", "o_ops", "r_bytes", "w_bytes", "o_bytes")]


class _BasicLimit(ctypes.Structure):
    _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", ctypes.c_uint32), ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", ctypes.c_uint32),
                ("Affinity", ctypes.c_size_t), ("PriorityClass", ctypes.c_uint32), ("SchedulingClass", ctypes.c_uint32)]


class _ExtendedLimit(ctypes.Structure):
    _fields_ = [("BasicLimitInformation", _BasicLimit), ("IoInfo", _IoCounters),
                ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]


def _job_handle():
    global _job
    if _job is None and os.name == "nt":
        try:
            k = _kernel32()
            h = k.CreateJobObjectW(None, None)
            info = _ExtendedLimit()
            info.BasicLimitInformation.LimitFlags = 0x2000          # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if h and k.SetInformationJobObject(h, 9, ctypes.byref(info), ctypes.sizeof(info)):
                _job = h
            else:
                _job = 0
        except (OSError, AttributeError):
            _job = 0
    return _job


def popen(argv, **kw) -> subprocess.Popen:
    """Popen whose process (and its children) end when the orchestrator ends, however it ends."""
    # a JARVIS Network worker runs its executors below normal priority: the device owner's own work comes first
    low = 0x00004000 if os.environ.get("JC_LOW_PRIORITY") else 0
    kw.setdefault("creationflags", (0x08000000 | low) if os.name == "nt" else 0)
    p = subprocess.Popen(argv, **kw)
    job = _job_handle()
    if job:
        try:
            _kernel32().AssignProcessToJobObject(job, ctypes.c_void_p(int(p._handle)))
        except (OSError, AttributeError, ValueError):
            pass
    return p


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    k = _kernel32()
    h = k.OpenProcess(0x1000, False, pid)                       # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return False
    try:
        code = ctypes.c_uint32()
        ok = k.GetExitCodeProcess(h, ctypes.byref(code))
        return bool(ok) and code.value == 259                    # STILL_ACTIVE
    finally:
        k.CloseHandle(h)


def run(argv, cwd=None, timeout=600, env=None, shell=False) -> tuple:
    """(exit code or None on timeout, combined output). The process tree is killed on timeout."""
    p = popen(argv, cwd=cwd, env=env, shell=shell, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
              stderr=subprocess.STDOUT)
    try:
        out, _ = p.communicate(timeout=timeout)
        return p.returncode, out.decode("utf-8", "replace")
    except subprocess.TimeoutExpired:
        kill_tree(p.pid)
        try:
            out, _ = p.communicate(timeout=30)
        except subprocess.TimeoutExpired:
            out = b""
        return None, out.decode("utf-8", "replace")


def kill_tree(pid: int) -> None:
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, creationflags=0x08000000)
    else:
        try:
            os.kill(pid, 9)
        except OSError:
            pass
