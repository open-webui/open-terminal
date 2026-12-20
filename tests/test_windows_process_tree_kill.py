import asyncio
import os
import sys
import time
from pathlib import Path
from unittest.mock import patch

import psutil
import pytest

from open_terminal.utils.runner import PipeRunner


@pytest.mark.skipif(os.name != "nt", reason="Windows process tree termination test")
def test_pipe_runner_kill_terminates_descendant_tree_and_stops_heartbeat(tmp_path: Path):
    pid_file = tmp_path / "child.pid"
    hb_file = tmp_path / "heartbeat.txt"

    child_script = tmp_path / "child.py"
    child_script.write_text(
        f"""
import os, pathlib, time
pathlib.Path({repr(str(pid_file))}).write_text(str(os.getpid()))
hb = pathlib.Path({repr(str(hb_file))})
for i in range(200):
    hb.write_text(str(i))
    time.sleep(0.05)
""",
        encoding="utf-8",
    )

    launcher_script = tmp_path / "launcher.py"
    launcher_script.write_text(
        f"""
import subprocess, sys
p = subprocess.Popen([sys.executable, {repr(str(child_script))}])
p.wait()
""",
        encoding="utf-8",
    )

    cmd = f'"{sys.executable}" "{launcher_script}"'

    async def scenario():
        runner = PipeRunner(cmd, str(tmp_path), None)
        await runner.start()
        try:
            deadline = time.monotonic() + 5.0
            while not pid_file.exists() or not hb_file.exists():
                assert time.monotonic() < deadline, "Timed out waiting for descendant heartbeat"
                await asyncio.sleep(0.05)

            child_pid = int(pid_file.read_text(encoding="utf-8").strip())
            assert psutil.pid_exists(child_pid)

            await runner.kill(force=False)
            assert not psutil.pid_exists(child_pid)

            hb_after_kill = hb_file.read_text(encoding="utf-8")
            await asyncio.sleep(0.25)
            assert hb_file.read_text(encoding="utf-8") == hb_after_kill
        finally:
            await runner.kill(force=True)
            await asyncio.wait_for(runner.wait(), timeout=5.0)

    asyncio.run(scenario())


@pytest.mark.skipif(os.name != "nt", reason="Windows taskkill fallback test")
def test_pipe_runner_taskkill_fallback_terminates_descendant_when_job_unavailable(tmp_path: Path):
    pid_file = tmp_path / "child_fallback.pid"
    child_script = tmp_path / "child_fallback.py"
    child_script.write_text(
        f"import os, pathlib, time\npathlib.Path({repr(str(pid_file))}).write_text(str(os.getpid()))\ntime.sleep(30)\n",
        encoding="utf-8",
    )
    cmd = f'"{sys.executable}" "{child_script}"'

    async def scenario():
        with patch("open_terminal.utils.runner._WindowsJobObject.assign_pid", return_value=None):
            runner = PipeRunner(cmd, str(tmp_path), None)
            await runner.start()
            try:
                deadline = time.monotonic() + 5.0
                while not pid_file.exists():
                    assert time.monotonic() < deadline, "Timed out waiting for fallback child"
                    await asyncio.sleep(0.05)

                child_pid = int(pid_file.read_text(encoding="utf-8").strip())
                assert psutil.pid_exists(child_pid)

                await runner.kill(force=False)
                assert not psutil.pid_exists(child_pid)
            finally:
                await runner.kill(force=True)
                await asyncio.wait_for(runner.wait(), timeout=5.0)

    asyncio.run(scenario())
