import asyncio
import logging

from _scheduler.local import LocalConfig, LocalExecutor


def _setup(tmp_path, body):
    root = tmp_path / "scripts"
    (root / "demo").mkdir(parents=True)
    (root / "demo" / "run.py").write_text(body)
    (root / ".env.test").write_text("")
    cfg = LocalConfig(True, root, None, None)
    return LocalExecutor(lambda: cfg, tmp_path / "state")


def test_start_and_kill_are_logged_and_lock_released(tmp_path, caplog):
    ex = _setup(tmp_path, "import time\ntime.sleep(60)\n")
    caplog.set_level(logging.INFO, logger="relay.scheduler.local")

    async def go():
        res = await ex.start_run(None, "rid-1", "demo/run.py", [], 0, 8)
        assert res.kind == "running"
        assert list(ex._locks.glob("*.lock"))
        await ex.kill(None, "rid-1")

    asyncio.run(go())
    assert "local run rid-1 started" in caplog.text
    assert "local run rid-1 killed" in caplog.text
    assert not list(ex._locks.glob("*.lock"))


def test_runner_kills_a_run_that_exceeds_its_timeout(tmp_path):
    import json
    import sys
    import time

    from _scheduler import local_runner

    (tmp_path / "s.py").write_text("import time\ntime.sleep(60)\n")
    t0 = time.time()
    local_runner.run(str(tmp_path), "r1", str(tmp_path), 1, None, str(tmp_path / "s.py"), [],
                     {".py": sys.executable})
    rc = json.loads((tmp_path / "r1.rc").read_text())
    assert rc["status"] == "timeout" and time.time() - t0 < 20
