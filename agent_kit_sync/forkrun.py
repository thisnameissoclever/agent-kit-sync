"""Run a Python hook in a forked copy of the dispatcher instead of a fresh interpreter.

Starting an interpreter costs far more than the hook's own work, and under heavy load one start can
outlast the hook's timeout. A hook that opts in with `fork = true` runs in a child made with
os.fork(): the interpreter is already running, so the child starts in microseconds. Each hook still
gets its own process, so a hook may call os._exit() or sys.exit(), keep module-level state, change its
environment or folder, or hang, without touching the dispatcher or another hook. A hung hook is
ended with SIGKILL at its deadline, the same as a subprocess.

What differs from `python hook.py`, and why a hook must opt in:
- The child inherits the dispatcher's interpreter, which runs with `-I -S`: no site-packages, and
  PYTHON* environment variables such as PYTHONPATH are ignored. An opted-in hook must use only the
  standard library and its own folder (that folder is put first on sys.path, as a script run would).
- The child inherits the dispatcher's imported modules.
- Daemon-less threads a hook leaves running are not waited for.
- Only POSIX has os.fork(). On Windows, and for any other runtime, the dispatcher keeps starting a
  subprocess.
"""

from __future__ import annotations

import io
import os
import selectors
import signal
import subprocess
import sys
import time


class ForkUnavailable(Exception):
    """This hook cannot run in a forked child here; the caller starts a subprocess instead."""


def available() -> bool:
    return hasattr(os, "fork") and not sys.platform.startswith("win") and os.environ.get("AGENT_KIT_SYNC_NO_FORK") != "1"


def _encoding(env: dict, stream) -> str:
    named = env.get("PYTHONIOENCODING", "").split(":")[0]
    if named:
        return named
    if env.get("PYTHONUTF8") == "1":
        return "utf-8"
    return getattr(stream, "encoding", None) or "utf-8"


def _exit_code(error: SystemExit) -> int:
    code = error.code
    if code is None:
        return 0
    if isinstance(code, int):
        return code & 0xFF
    sys.stderr.write(str(code) + "\n")
    return 1


def _stdin_errors(env: dict) -> str:
    """Python's own choice for sys.stdin and sys.stdout.

    The handler after the colon in PYTHONIOENCODING wins. When PYTHONIOENCODING names an encoding with no
    handler, CPython uses strict. Only when it names no encoding does the choice fall back to surrogateescape
    (UTF-8 mode, or the C locale as the dispatcher sees it) or else strict.
    """
    encoding, _colon, handler = env.get("PYTHONIOENCODING", "").partition(":")
    if handler:
        return handler
    if encoding:
        return "strict"
    if env.get("PYTHONUTF8") == "1":
        return "surrogateescape"
    return getattr(sys.__stdin__, "errors", None) or "strict"


def _quit(code=None):
    raise SystemExit(code)


def _child(path: str, args: list, env: dict, cwd, fds: tuple, close: tuple) -> None:
    """Runs in the forked child and never returns."""
    code = 70
    stdin_r, stdout_w, stderr_w = fds
    try:
        os.dup2(stdin_r, 0)
        os.dup2(stdout_w, 1)
        os.dup2(stderr_w, 2)
        for fd in set(close) | set(fds):
            if fd > 2:
                try:
                    os.close(fd)
                except OSError:
                    pass
        os.environ.clear()
        os.environ.update(env)
        if cwd:
            os.chdir(cwd)
        errors = _stdin_errors(env)
        sys.stdin = sys.__stdin__ = open(0, "r", encoding=_encoding(env, sys.__stdin__), errors=errors, newline="\n", closefd=False)
        sys.stdout = sys.__stdout__ = open(1, "w", encoding=_encoding(env, sys.__stdout__), errors=errors, newline="\n", closefd=False)
        sys.stderr = sys.__stderr__ = open(2, "w", encoding=_encoding(env, sys.__stderr__), errors="backslashreplace", buffering=1, newline="\n", closefd=False)
        # The site module adds exit and quit, and the dispatcher runs with -S.
        import builtins
        builtins.exit = builtins.quit = _quit
        sys.argv = [path] + list(args)
        sys.path.insert(0, os.path.dirname(os.path.abspath(path)))
        import runpy
        code = 0
        try:
            runpy.run_path(path, run_name="__main__")
        except SystemExit as error:
            code = _exit_code(error)
        except BaseException:
            import traceback
            traceback.print_exc()
            code = 1
        try:
            import atexit
            atexit._run_exitfuncs()
        except BaseException:
            pass
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.flush()
            except BaseException:
                code = code or 1
    except BaseException as error:
        code = code or 70
        # A failure while setting up the child: say so on the stderr pipe, which may not be fd 2 yet.
        text = f"agent-kit-sync could not start the forked hook: {type(error).__name__}: {error}\n".encode("utf-8", "replace")
        for fd in (2, stderr_w):
            try:
                os.write(fd, text)
                break
            except BaseException:
                continue
    finally:
        os._exit(code)


def _decode_status(status: int) -> int:
    if hasattr(os, "waitstatus_to_exitcode"):
        return os.waitstatus_to_exitcode(status)
    return -os.WTERMSIG(status) if os.WIFSIGNALED(status) else os.WEXITSTATUS(status)


def _reap(pid: int, deadline: float):
    """Wait for the child until the deadline; None when it is still running."""
    while True:
        try:
            done, status = os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:
            return 0  # SIGCHLD is ignored, so the child was reaped on exit; subprocess reports 0 here too.
        if done:
            return _decode_status(status)
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.002)


def run(path: str, args: list, data: bytes, env: dict, cwd, timeout) -> subprocess.CompletedProcess:
    """Run the hook in a child; same result and TimeoutExpired as subprocess.run with captured output."""
    cmd = [sys.executable, path] + list(args)
    started = time.monotonic()
    deadline = started + timeout if timeout is not None else float("inf")
    try:
        in_r, in_w = os.pipe()
        out_r, out_w = os.pipe()
        err_r, err_w = os.pipe()
    except OSError as error:
        raise ForkUnavailable(str(error)) from None
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except (OSError, ValueError):
            pass
    try:
        pid = os.fork()
    except OSError as error:
        for fd in (in_r, in_w, out_r, out_w, err_r, err_w):
            os.close(fd)
        raise ForkUnavailable(str(error)) from None
    if pid == 0:
        _child(path, args, env, cwd, (in_r, out_w, err_w), (in_w, out_r, err_r))
    for fd in (in_r, out_w, err_w):
        os.close(fd)
    chunks = {out_r: [], err_r: []}
    selector = selectors.DefaultSelector()
    try:
        os.set_blocking(in_w, False)
        sent = 0
        if data:
            selector.register(in_w, selectors.EVENT_WRITE)
        else:
            os.close(in_w)
            in_w = None
        selector.register(out_r, selectors.EVENT_READ)
        selector.register(err_r, selectors.EVENT_READ)
        open_reads = 2
        # Keep sending input until it is all sent, the child closes its end (EPIPE), or the deadline passes,
        # even after both outputs end.
        while open_reads or in_w is not None:
            left = deadline - time.monotonic()
            if left <= 0:
                raise subprocess.TimeoutExpired(cmd, timeout)
            for key, _events in selector.select(min(left, 0.5)):
                fd = key.fd
                if fd == in_w:
                    try:
                        sent += os.write(in_w, data[sent:sent + 65536])
                    except BlockingIOError:
                        continue
                    except OSError:
                        sent = len(data)
                    if sent >= len(data):
                        selector.unregister(in_w)
                        os.close(in_w)
                        in_w = None
                        data = b""
                else:
                    block = os.read(fd, 65536)
                    if block:
                        chunks[fd].append(block)
                    else:
                        selector.unregister(fd)
                        open_reads -= 1
        code = _reap(pid, deadline)
        if code is None:
            raise subprocess.TimeoutExpired(cmd, timeout)
        pid = 0
        return subprocess.CompletedProcess(cmd, code, b"".join(chunks[out_r]), b"".join(chunks[err_r]))
    finally:
        selector.close()
        if in_w is not None:
            os.close(in_w)
        os.close(out_r)
        os.close(err_r)
        if pid:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
            try:
                os.waitpid(pid, 0)
            except OSError:
                pass
