from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from _scheduler.executor_client import StartResult
from _scheduler.local_proc import kill_tree, pid_alive, proc_ctime
from _scheduler.local_runner import release_lock, resolve_command, write_json_atomic
from _scheduler.model import relative_ok

logger = logging.getLogger("relay.scheduler.local")

RUNNER = str(Path(__file__).with_name("local_runner.py"))
DETACHED = 0x00000008 | 0x00000200 | 0x08000000
BREAKAWAY = 0x01000000
RUN_FILE_EXTS = (".run", ".rc", ".out", ".err", ".pids", ".kill")
KEEP_SECONDS = 7 * 24 * 3600
SCRIPT_EXTS = (".py", ".cmd", ".bat", ".ps1", ".sh")
DISABLED_TEXT = "local scripts are disabled (scheduler.local.enabled is false)"


@dataclass(frozen=True)
class LocalConfig:
    enabled: bool
    root: Path
    python: Optional[str]
    config_dir: Optional[Path]


def local_config(settings) -> LocalConfig:
    local = settings.local
    root = os.environ.get("RELAY_SCRIPTS_ROOT") or local.scripts_root or str(Path(__file__).resolve().parents[3] / "scripts")
    python = os.environ.get("RELAY_SCRIPTS_PYTHON") or local.python
    config_dir = os.environ.get("RELAY_SCRIPTS_CONFIG_DIR") or local.config_dir
    return LocalConfig(local.enabled, Path(root), python, Path(config_dir) if config_dir else None)


def resolve_script(root: Path, script: str) -> tuple[Optional[Path], Optional[str]]:
    rel = script.strip().replace("\\", "/")
    if "\0" in rel:
        return None, "invalid_path"
    if not relative_ok(rel):
        return None, "outside_scripts_dir"
    real_root = root.resolve()
    try:
        path = (real_root / rel).resolve()
    except (OSError, ValueError):
        return None, "invalid_path"
    if not path.is_relative_to(real_root):
        return None, "outside_scripts_dir"
    return path, None


def script_problem(root: Path, script: str) -> Optional[str]:
    """Why a local script path can't be scheduled, or None. Used on create and on update when the path changes."""
    path, err = resolve_script(root, script)
    if err == "outside_scripts_dir":
        return "script resolves outside the scripts root"
    if err:
        return "script path is not valid"
    if path.is_dir():
        return f"script is a folder, not a file: {script}"
    if not path.is_file():
        return f"script file does not exist under the scripts root: {script}"
    if path.suffix.lower() not in SCRIPT_EXTS:
        return f"unsupported script type {path.suffix or '(none)'}; use one of {', '.join(SCRIPT_EXTS)}"
    return None


def scripts_python(cfg: LocalConfig) -> tuple[str, Optional[str]]:
    if cfg.python:
        return cfg.python, None
    venv = cfg.root / ".venv"
    exe = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if exe.is_file():
        return str(exe), None
    return sys.executable, f"no {venv} found; using the relay's own interpreter {sys.executable}"


def script_config_path(cfg: LocalConfig, script: Path) -> Path:
    if cfg.config_dir:
        candidate = cfg.config_dir / script.parent.name / "config.json"
        if candidate.is_file():
            return candidate
    return script.parent / "config.json"


def env_file_path(cfg: LocalConfig, env: str) -> Path:
    return (cfg.config_dir or cfg.root) / f".env.{env}"


def _read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _tail(path: Path, kb: int) -> str:
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - max(1, int(kb)) * 1024))
            return f.read().decode("utf-8", errors="replace")
    except OSError:
        return ""


def _capped(path: Path, cap: int) -> str:
    try:
        size = path.stat().st_size
    except OSError:
        return ""
    text = _tail(path, max(1, cap // 1024))
    return f"... truncated, showing last {cap // 1024} KB of {size} bytes ...\n" + text if size > cap else text


def _iso(ts: Optional[float]) -> Optional[str]:
    return None if ts is None else datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class LocalExecutor:
    """Same call shape as ExecutorClient; `machine` is ignored. State lives in files so runs survive a relay restart."""

    def __init__(self, config_getter: Callable[[], LocalConfig], state_dir: Path | str):
        self._cfg = config_getter
        self._runs = Path(state_dir) / "local_runs"
        self._locks = self._runs / "locks"
        self._warned = False

    def unavailable(self, script: str, env: Optional[str] = None) -> Optional[str]:
        cfg = self._cfg()
        if not cfg.enabled:
            return DISABLED_TEXT
        path, err = resolve_script(cfg.root, script)
        if err:
            return f"script not found: {script} ({err})"
        if not path.is_file():
            return f"script not found: {path}"
        env = env or "test"
        if not env_file_path(cfg, env).is_file():
            return f"env_file_missing: .env.{env}"
        return None

    async def check_script(self, machine, script: str) -> dict:
        cfg = self._cfg()
        path, err = resolve_script(cfg.root, script)
        if err:
            return {"exists": False, "is_file": False, "error": err}
        return {"exists": path.exists(), "is_file": path.is_file(), "resolved": str(path)}

    def _p(self, run_id: str, ext: str) -> Path:
        return self._runs / (run_id + ext)

    def output(self, run_id: str, cap: int = 200 * 1024) -> tuple[str, str]:
        return _capped(self._p(run_id, ".out"), cap), _capped(self._p(run_id, ".err"), cap)

    def _lock_path(self, script: Path, env: str) -> Path:
        key = os.path.normpath(os.path.abspath(script)).lower() + "|" + env
        return self._locks / (hashlib.sha1(key.encode("utf-8")).hexdigest() + ".lock")

    async def start_run(self, machine, run_id: str, script: str, args: list[str], timeout_s: float, output_tail_kb: int, env: Optional[str] = None) -> StartResult:
        cfg = self._cfg()
        path, err = resolve_script(cfg.root, script)
        if err or not cfg.enabled or not path.is_file():
            body = {"run_id": run_id, "status": "script_not_found"}
            if err:
                body["error"] = err
            elif not cfg.enabled:
                body["error"] = "local_disabled"
            return StartResult("script_not_found", body)
        if self._p(run_id, ".run").exists():
            return StartResult("running", {})
        env_name = env or "test"
        env_file = env_file_path(cfg, env_name)
        if not env_file.is_file():
            return StartResult("script_not_found", {"run_id": run_id, "status": "script_not_found", "error": f"env_file_missing: .env.{env_name}"})
        python, warn = scripts_python(cfg)
        if warn and not self._warned:
            self._warned = True
            logger.warning(warn)
        interpreters = {".py": python}
        if resolve_command(str(path), args, interpreters)[3]:
            return StartResult("script_not_found", {"run_id": run_id, "status": "script_not_found", "error": "unsupported_on_this_os"})
        self._locks.mkdir(parents=True, exist_ok=True)
        lock = self._lock_path(path, env_name)
        held = _read_json(lock)
        if held and pid_alive(held.get("pid"), held.get("ctime")):
            return StartResult("locked", {"run_id": run_id, "status": "locked", "locked_by": held.get("run_id")})
        env = {**os.environ, "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8", "SCRIPT_CONFIG": str(script_config_path(cfg, path)),
               "SCRIPT_ENV": env_name, "SCRIPT_ENV_FILE": str(env_file.resolve())}
        cmd = [sys.executable, RUNNER, "--run-dir", str(self._runs), "--run-id", run_id, "--cwd", str(path.parent),
               "--timeout", str(int(timeout_s or 0)), "--lock", str(lock), "--interpreters", json.dumps(interpreters), "--", str(path), *args]
        meta = {"run_id": run_id, "script": str(path), "tail_kb": output_tail_kb, "started": time.time(), "runner_pid": 0, "runner_ctime": None}
        write_json_atomic(str(self._p(run_id, ".run")), meta)
        kw = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True, env=env)
        try:
            if os.name != "nt":
                proc = subprocess.Popen(cmd, start_new_session=True, **kw)
            else:
                try:
                    proc = subprocess.Popen(cmd, creationflags=DETACHED | BREAKAWAY, **kw)
                except OSError:
                    proc = subprocess.Popen(cmd, creationflags=DETACHED, **kw)
        except OSError as exc:
            self._p(run_id, ".run").unlink(missing_ok=True)
            raise RuntimeError(f"cannot launch local runner: {exc}") from exc
        meta.update(runner_pid=proc.pid, runner_ctime=proc_ctime(proc.pid))
        write_json_atomic(str(self._p(run_id, ".run")), meta)
        write_json_atomic(str(lock), {"run_id": run_id, "pid": proc.pid, "ctime": meta["runner_ctime"], "script": str(path)})
        logger.info("local run %s started: script=%s env=%s runner_pid=%s", run_id, path, env_name, proc.pid)
        return StartResult("running", {"run_id": run_id, "status": "running"})

    def _derive(self, meta: dict) -> dict:
        rid = meta["run_id"]
        rc = _read_json(self._p(rid, ".rc"))
        if rc is None and pid_alive(meta.get("runner_pid"), meta.get("runner_ctime")):
            return {"status": "running", "exit_code": None, "ended": None}
        if rc is None:
            rc = _read_json(self._p(rid, ".rc"))
        killed = self._p(rid, ".kill").exists()
        if rc is None:
            return {"status": "killed" if killed else "lost", "exit_code": None, "ended": time.time()}
        status, code = rc.get("status", "finished"), rc.get("exit_code")
        if status == "finished" and killed:
            status, code = "killed", None
        return {"status": status, "exit_code": code, "ended": rc.get("ended_at"), "started": rc.get("started_at")}

    async def get_run(self, machine, run_id: str) -> Optional[dict]:
        meta = _read_json(self._p(run_id, ".run"))
        if not meta or meta.get("run_id") != run_id:
            return None
        st = self._derive(meta)
        started = st.get("started") or meta.get("started") or time.time()
        end = st["ended"] if st["ended"] is not None else time.time()
        kb = meta.get("tail_kb") or 64
        pids = _read_json(self._p(run_id, ".pids")) or {}
        return {
            "run_id": run_id, "script_path": meta.get("script"), "interpreter": pids.get("interpreter"),
            "status": st["status"], "exit_code": st["exit_code"], "started_at": _iso(started),
            "ended_at": _iso(st["ended"]) if st["status"] != "running" else None,
            "duration_ms": max(0, int((end - started) * 1000)),
            "stdout_tail": _tail(self._p(run_id, ".out"), kb), "stderr_tail": _tail(self._p(run_id, ".err"), kb),
        }

    async def kill(self, machine, run_id: str) -> None:
        meta = _read_json(self._p(run_id, ".run"))
        if meta and self._derive(meta)["status"] == "running":
            await asyncio.to_thread(self._kill, meta)

    def _kill(self, meta: dict) -> None:
        rid = meta["run_id"]
        self._p(rid, ".kill").write_text("1")
        kill_tree(meta["runner_pid"])
        child = (_read_json(self._p(rid, ".pids")) or {}).get("child_pid")
        if child and os.name != "nt":
            kill_tree(child)
        end = time.time() + 15
        while pid_alive(meta["runner_pid"], meta.get("runner_ctime")) and time.time() < end:
            time.sleep(0.1)
        gone = not pid_alive(meta["runner_pid"], meta.get("runner_ctime"))
        if gone:
            for lock in self._locks.glob("*.lock"):
                release_lock(str(lock), rid)  # a killed runner never releases its own lock; release_lock only removes it if run_id matches
        logger.info("local run %s killed (stop requested): script=%s runner_gone=%s", rid, meta.get("script"), gone)

    def purge(self) -> None:
        cutoff = time.time() - KEEP_SECONDS
        for f in self._runs.glob("*"):
            if f.suffix in RUN_FILE_EXTS:
                try:
                    if f.stat().st_mtime < cutoff:
                        f.unlink()
                except OSError:
                    pass
