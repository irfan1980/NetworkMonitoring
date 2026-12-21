from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time

try:  # run as a script by the executor, imported as a package module by the relay
    from local_proc import kill_tree, proc_ctime
except ImportError:
    from _scheduler.local_proc import kill_tree, proc_ctime


def quote_arg(arg):
    return '"' + arg.replace('"', '""') + '"'


def cmd_line(script, args):
    return 'cmd.exe /d /s /c "' + " ".join(quote_arg(a) for a in (script, *args)) + '"'


def write_json_atomic(path, obj):
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f)
    for _ in range(100):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            time.sleep(0.05)
    os.replace(tmp, path)


def find_exe(name):
    if os.path.isabs(name):
        return name if os.path.isfile(name) else None
    return shutil.which(name)


def resolve_command(script, args, interpreters=None):
    ext = os.path.splitext(script)[1].lower()
    mapped = {str(k).lower(): v for k, v in (interpreters or {}).items()}
    if ext in mapped:
        exe = find_exe(mapped[ext])
        if not exe:
            return None, mapped[ext], None, f"interpreter {mapped[ext]!r} for {ext} not found"
        return [exe, script, *args], exe, None, None
    if os.name == "nt":
        if ext in (".cmd", ".bat"):
            return cmd_line(script, args), shutil.which("cmd.exe") or "cmd.exe", None, None
        if ext == ".ps1":
            exe = shutil.which("powershell.exe") or "powershell.exe"
            return [exe, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", script, *args], exe, None, None
        if ext == ".py":
            return _python_command(script, args, ("python",))
        if ext == ".sh":
            return None, None, None, "unsupported_on_this_os: .sh scripts need an interpreters mapping on Windows"
        if ext in (".exe", ".com"):
            return [script, *args], script, None, None
        return cmd_line(script, args), shutil.which("cmd.exe") or "cmd.exe", None, None
    if ext in (".cmd", ".bat"):
        return None, None, None, f"unsupported_on_this_os: {ext} scripts need an interpreters mapping on Linux"
    if ext == ".py":
        return _python_command(script, args, ("python3", "python"))
    if ext == ".ps1":
        exe = shutil.which("pwsh")
        if not exe:
            return None, None, None, "pwsh not found on PATH for a .ps1 script"
        return [exe, "-NoProfile", "-File", script, *args], exe, None, None
    if ext != ".sh" and os.access(script, os.X_OK):
        return [script, *args], script, None, None
    return ["/bin/sh", script, *args], "/bin/sh", None, None


def _python_command(script, args, names):
    for n in names:
        exe = shutil.which(n)
        if exe:
            return [exe, script, *args], exe, None, None
    own = os.environ.get("SCHEDULER_SERVICE_PYTHON") or sys.executable
    warn = f"{'/'.join(names)} not found on PATH; using the service's own interpreter {own}"
    return [own, script, *args], own, warn, None


def release_lock(lock_path, run_id):
    try:
        with open(lock_path, "r", encoding="utf-8") as f:
            if json.load(f).get("run_id") != run_id:
                return
        os.unlink(lock_path)
    except (OSError, ValueError):
        pass


def run(run_dir, run_id, cwd, timeout, lock, script, args, interpreters=None):
    base = os.path.join(run_dir, run_id)
    started = time.time()
    pids = {"runner_pid": os.getpid(), "runner_ctime": proc_ctime(os.getpid()), "child_pid": None,
            "child_ctime": None, "interpreter": None}
    status, code = "finished", None
    cmd, pids["interpreter"], warn, err = resolve_command(script, args, interpreters)
    write_json_atomic(base + ".pids", pids)
    try:
        with open(base + ".out", "wb") as fo, open(base + ".err", "wb") as fe:
            if warn:
                fe.write(f"[scheduler] WARNING: {warn}\n".encode("utf-8", errors="replace"))
                fe.flush()
            try:
                if err:
                    raise OSError(err)
                if os.name == "nt":
                    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=fo, stderr=fe, cwd=cwd,
                                            creationflags=0x08000000)
                else:
                    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=fo, stderr=fe, cwd=cwd,
                                            start_new_session=True)
            except OSError as ex:
                fe.write(f"[scheduler] cannot start script: {ex}\n".encode("utf-8", errors="replace"))
                code = 127
            else:
                pids["child_pid"] = proc.pid
                pids["child_ctime"] = proc_ctime(proc.pid)
                try:
                    write_json_atomic(base + ".pids", pids)
                except OSError:
                    pass
                try:
                    code = proc.wait(timeout=timeout or None)
                except subprocess.TimeoutExpired:
                    status = "timeout"
                    kill_tree(proc.pid)
                    try:
                        code = proc.wait(timeout=30)
                    except subprocess.TimeoutExpired:
                        code = None
    finally:
        write_json_atomic(base + ".rc", {"exit_code": code, "started_at": started, "ended_at": time.time(),
                                         "status": status})
        if lock:
            release_lock(lock, run_id)


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--" not in argv:
        print("usage: scheduler_runner --run-dir D --run-id ID --cwd D [--timeout S] [--lock F] -- script [args...]",
              file=sys.stderr)
        return 2
    cut = argv.index("--")
    ap = argparse.ArgumentParser()
    ap.add_argument("--run-dir", required=True)
    ap.add_argument("--run-id", required=True)
    ap.add_argument("--cwd", required=True)
    ap.add_argument("--timeout", type=int, default=0)
    ap.add_argument("--lock", default=None)
    ap.add_argument("--interpreters", default="{}")
    ns = ap.parse_args(argv[:cut])
    script, *args = argv[cut + 1:]
    run(ns.run_dir, ns.run_id, ns.cwd, ns.timeout, ns.lock, script, args, json.loads(ns.interpreters))
    return 0


if __name__ == "__main__":
    sys.exit(main())
