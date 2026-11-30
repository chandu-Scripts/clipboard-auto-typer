import pytest

import main


@pytest.fixture(autouse=True)
def isolated_crash_log(tmp_path, monkeypatch):
    """The app logs events (sent/received/job start/end) to crash.log; tests
    must never write into the developer's real log."""
    monkeypatch.setattr(main, "CRASH_LOG_PATH", str(tmp_path / "crash.log"))
