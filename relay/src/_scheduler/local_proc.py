from __future__ import annotations

import os
import signal
import subprocess

STILL_ACTIVE = 259


def _win_ctime(pid):
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = wintypes.HANDLE
    h = k32.OpenProcess(0x1000, False, pid)
    if not h:
        return None, ctypes.get_last_error() == 5
    try:
        t = [wintypes.FILETIME() for _ in range(4)]
        ok = k32.GetProcessTimes(h, *[ctypes.byref(x) for x in t])
        code = wintypes.DWORD()
        k32.GetExitCodeProcess(h, ctypes.byref(code))
        created = ((t[0].dwHighDateTime << 32) | t[0].dwLowDateTime) if ok else None
        return created, code.value == STILL_ACTIVE
    finally:
        k32.CloseHandle(h)


def _proc_stat(pid):
    try:
        with open(f"/proc/{pid}/stat", "rb") as f:
            raw = f.read().decode("utf-8", errors="replace")
    except OSError:
        return None
    rest = raw[raw.rindex(")") + 2:].split()
    return rest[0], int(rest[19])


def proc_ctime(pid):
    if not pid or pid < 0:
        return None
    if os.name == "nt":
        created, _ = _win_ctime(pid)
        return created
    st = _proc_stat(pid)
    return st[1] if st else None


def pid_alive(pid, ctime=None):
    if not pid or pid < 0:
        return False
    if os.name == "nt":
        created, active = _win_ctime(pid)
        if not active:
            return False
        return ctime is None or created is None or created == ctime
    if os.path.isdir("/proc/self"):
        st = _proc_stat(pid)
        if st is None or st[0] in ("Z", "X"):
            return False
        return ctime is None or st[1] == ctime
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def kill_tree(pid):
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=30)
        return
    for fn in (lambda: os.killpg(pid, signal.SIGKILL), lambda: os.kill(pid, signal.SIGKILL)):
        try:
            fn()
        except OSError:
            pass
