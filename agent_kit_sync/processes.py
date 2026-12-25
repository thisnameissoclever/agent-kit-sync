"""Launch automated child processes without opening Windows console windows."""

from __future__ import annotations

import os
import signal
import subprocess
import sys

END_LIMIT = 10   # Seconds to collect what a killed tree had already written.


def options(kwargs):
    result = dict(kwargs)
    if sys.platform.startswith("win"):
        flags = result.get("creationflags", 0)
        if flags & (0x00000008 | 0x00000010):
            raise ValueError("Automated processes cannot use DETACHED_PROCESS or CREATE_NEW_CONSOLE")
        result["creationflags"] = flags | 0x08000000  # CREATE_NO_WINDOW
    return result


def run(*args, kill_tree=False, **kwargs):
    """subprocess.run without a console window. With `kill_tree`, a timeout or an interrupt ends every process the command
    started, not only the command: a hook or a helper left running would otherwise go on working, or keep a pipe open."""
    if kill_tree:
        return _run_tree(*args, **kwargs)
    return subprocess.run(*args, **options(kwargs))


def _run_tree(cmd, *, input=None, timeout=None, **kwargs):
    if input is not None:
        kwargs["stdin"] = subprocess.PIPE
    windows = sys.platform.startswith("win")
    if windows:
        kwargs["creationflags"] = kwargs.get("creationflags", 0) | 0x00000004   # CREATE_SUSPENDED, until it is in its job
    else:
        kwargs["start_new_session"] = True   # its own process group
    with popen(cmd, **kwargs) as process:
        job = _job(process) if windows else None
        try:
            stdout, stderr = process.communicate(input, timeout)
        except BaseException:
            _end_tree(process, job)
            try:
                process.communicate(timeout=END_LIMIT)
            except (subprocess.TimeoutExpired, OSError, ValueError):
                pass
            raise
        finally:
            if job is not None:
                job[0].CloseHandle(job[1])
    return subprocess.CompletedProcess(cmd, process.returncode, stdout, stderr)


def _job(process):
    """(kernel32, a job object holding `process`), then let the suspended process run. None when Windows refuses the job."""
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateJobObjectW.argtypes = (wintypes.LPVOID, wintypes.LPCWSTR)
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
    kernel32.TerminateJobObject.argtypes = (wintypes.HANDLE, wintypes.UINT)
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    ntdll = ctypes.WinDLL("ntdll")
    ntdll.NtResumeProcess.argtypes = (wintypes.HANDLE,)
    handle = wintypes.HANDLE(int(process._handle))
    job = kernel32.CreateJobObjectW(None, None)
    if job and not kernel32.AssignProcessToJobObject(job, handle):
        kernel32.CloseHandle(job)
        job = None
    ntdll.NtResumeProcess(handle)
    return (kernel32, job) if job else None


def _end_tree(process, job):
    if job is not None:
        job[0].TerminateJobObject(job[1], 1)
    elif not sys.platform.startswith("win"):
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except OSError:
            pass
    process.kill()


def popen(*args, **kwargs):
    return subprocess.Popen(*args, **options(kwargs))
