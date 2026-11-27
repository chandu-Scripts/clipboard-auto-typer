"""A newer copy of the app replaces the running one - tested with real processes."""
import json
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

import single_instance

REPO = str(Path(__file__).resolve().parent.parent)

CHILD = """
import os, sys, time
sys.path.insert(0, sys.argv[5])
import single_instance
name, pid_path, mode, ready = sys.argv[1:5]
instance = single_instance.SingleInstance(name, pid_path)
assert instance.acquire()
if mode == "listening":
    instance.watch_for_replacement(lambda: os._exit(0))   # a healthy app exits politely
open(ready, "w").write("ready")
time.sleep(120)                                           # "frozen" mode never listens
"""


@pytest.fixture
def workspace(tmp_path):
    children = []

    def spawn(name, pid_path, mode):
        ready = tmp_path / f"ready-{uuid.uuid4().hex}"
        script = tmp_path / "child.py"
        script.write_text(CHILD, encoding="utf-8")
        proc = subprocess.Popen([sys.executable, str(script), name, str(pid_path), mode, str(ready), REPO])
        children.append(proc)
        deadline = time.time() + 15
        while not ready.exists():
            assert proc.poll() is None and time.time() < deadline, "child did not start"
            time.sleep(0.05)
        return proc

    yield tmp_path, spawn
    for proc in children:
        if proc.poll() is None:
            proc.kill()
        proc.wait(5)


def test_first_copy_just_starts_and_records_itself(workspace):
    tmp_path, _ = workspace
    pid_path = tmp_path / "instance.pid"
    instance = single_instance.SingleInstance(f"test-{uuid.uuid4().hex}", str(pid_path))
    assert instance.acquire()
    assert json.loads(pid_path.read_text())["pid"] == __import__("os").getpid()
    instance.release()
    assert not pid_path.exists()


def test_running_copy_that_listens_exits_politely(workspace):
    tmp_path, spawn = workspace
    name, pid_path = f"test-{uuid.uuid4().hex}", tmp_path / "instance.pid"
    old = spawn(name, pid_path, "listening")
    old_pid = json.loads(pid_path.read_text())["pid"]

    new = single_instance.SingleInstance(name, str(pid_path), polite_wait_seconds=10)
    assert new.acquire()
    assert old.wait(5) == 0  # left on its own (exit code 0), was not killed
    assert json.loads(pid_path.read_text())["pid"] != old_pid
    new.release()


def test_frozen_copy_that_ignores_the_request_is_killed(workspace):
    tmp_path, spawn = workspace
    name, pid_path = f"test-{uuid.uuid4().hex}", tmp_path / "instance.pid"
    old = spawn(name, pid_path, "frozen")

    new = single_instance.SingleInstance(name, str(pid_path), polite_wait_seconds=0.5)
    assert new.acquire()
    assert old.wait(5) == 1  # TerminateProcess exit code
    new.release()


def test_a_reused_pid_is_never_killed(workspace):
    """If the recorded PID now belongs to a different program, leave it alone."""
    tmp_path, spawn = workspace
    name, pid_path = f"test-{uuid.uuid4().hex}", tmp_path / "instance.pid"
    frozen = spawn(name, pid_path, "frozen")
    bystander = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    try:
        # PID file now points at an unrelated process, with the wrong start time.
        pid_path.write_text(json.dumps({"pid": bystander.pid, "created": "1999-01-01T00:00:00"}))
        new = single_instance.SingleInstance(
            name, str(pid_path), polite_wait_seconds=0.3, kill_wait_seconds=0.5
        )
        assert not new.acquire()  # could not remove the old copy
        assert bystander.poll() is None  # and did not kill the bystander
        assert frozen.poll() is None
    finally:
        bystander.kill()
        bystander.wait(5)
