"""Small Windows process/mutex and monitored-subprocess helpers."""
from __future__ import annotations

import subprocess
import time
from contextlib import contextmanager

import voice_errors

_CREATE_NO_WINDOW = int(getattr(subprocess, "CREATE_NO_WINDOW", 0))


class MutexBusy(RuntimeError):
    """A named mutex is already held and the wait timed out."""


def create_no_window() -> int:
    """Return the subprocess flag that hides a console window on Windows."""
    return _CREATE_NO_WINDOW


@contextmanager
def named_mutex(name: str, wait_seconds: float = 0.0, poll_seconds: float = 0.02):
    """Hold a named Windows mutex, optionally waiting up to wait_seconds."""
    import ctypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_int
    deadline = time.monotonic() + max(0.0, wait_seconds)
    while True:
        handle = kernel32.CreateMutexW(None, 0, name)
        if not handle:
            raise voice_errors.VoiceError(f"could not create mutex {name}")
        if ctypes.get_last_error() != 183:  # ERROR_ALREADY_EXISTS
            break
        kernel32.CloseHandle(handle)
        if time.monotonic() >= deadline:
            raise MutexBusy(name)
        time.sleep(poll_seconds)
    try:
        yield
    finally:
        kernel32.CloseHandle(handle)


def mutex_held(name: str) -> bool:
    """Return True when a named Windows mutex currently exists."""
    import ctypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_int
    handle = kernel32.CreateMutexW(None, 0, name)
    if not handle:
        return True
    held = ctypes.get_last_error() == 183
    kernel32.CloseHandle(handle)
    return held


def stop_reason(stop_check) -> str | None:
    """Evaluate a stop callback, converting failures into a conservative reason."""
    if stop_check is None:
        return None
    try:
        reason = stop_check()
    except Exception:
        return "control state is unavailable"
    return str(reason) if reason else None


def terminate_process(proc: subprocess.Popen, grace: float = 0.5) -> None:
    """Terminate a child process, escalating to kill after grace seconds."""
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=grace)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=1.0)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def run_monitored(cmd: list[str], *, timeout: float, stop_check=None,
                  input_bytes: bytes | None = None) -> tuple[int, str, str]:
    """Run a child command, aborting it when stop_check reports a reason.

    Returns (returncode, stdout, stderr) with UTF-8 decoding. Raises
    VoiceAborted on stop and VoiceError on timeout.
    """
    kwargs = {}
    if input_bytes is None:
        kwargs["stdin"] = subprocess.DEVNULL
    else:
        kwargs["stdin"] = subprocess.PIPE
    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        creationflags=create_no_window(), **kwargs,
    )
    try:
        if input_bytes is not None and proc.stdin is not None:
            try:
                proc.stdin.write(input_bytes)
                proc.stdin.close()
            except OSError:
                pass
        deadline = time.monotonic() + timeout
        while proc.poll() is None:
            reason = stop_reason(stop_check)
            if reason:
                terminate_process(proc)
                raise voice_errors.VoiceAborted(reason)
            if time.monotonic() >= deadline:
                terminate_process(proc)
                raise voice_errors.VoiceError(f"voice helper timed out after {timeout:.0f}s")
            time.sleep(0.05)
        out, err = proc.communicate(timeout=2)
        return (proc.returncode, out.decode("utf-8", "replace"),
                err.decode("utf-8", "replace"))
    finally:
        if proc.poll() is None:
            terminate_process(proc)
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            try:
                if pipe is not None:
                    pipe.close()
            except Exception:
                pass
