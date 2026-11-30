"""Crash-log diagnostics: events, stall detection and the GUI-thread probe."""
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import main


def log_text():
    try:
        return open(main.CRASH_LOG_PATH, encoding="utf-8").read()
    except OSError:
        return ""


def wait_for(condition, seconds=5):
    deadline = time.time() + seconds
    while time.time() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return False


def test_log_event_writes_a_timestamped_event_line():
    main.log_event("SENT 12 chars via lan in 0.1s (HTTP 200)")
    assert "EVENT SENT 12 chars via lan in 0.1s (HTTP 200)" in log_text()


def test_slow_word_call_is_logged_and_busy_marker_is_cleared(monkeypatch):
    monkeypatch.setattr(main, "SLOW_CALL_SECONDS", 0.05)
    typer = main.AutoTyper()
    with typer._busy("Word write"):
        assert typer.busy_since is not None and typer.busy_what == "Word write"
        time.sleep(0.1)
    assert typer.busy_since is None
    assert "EVENT SLOW Word write took" in log_text()
    with typer._busy("fast"):
        pass
    assert "SLOW fast" not in log_text()


def stall_app(busy_since=None, waiting=None, holder=None):
    return SimpleNamespace(
        typer=SimpleNamespace(busy_since=busy_since, busy_what="Word write"),
        job_waiting=waiting or {}, job_holder=holder)


def test_stall_reason_reports_a_word_call_that_never_returns():
    now = time.monotonic()
    assert main.App.stall_reason(stall_app()) is None
    assert main.App.stall_reason(stall_app(busy_since=now - 5)) is None  # a normal slow call
    reason = main.App.stall_reason(stall_app(busy_since=now - 60))
    assert "stuck" in reason and "Word write" in reason


def test_stall_reason_reports_a_copy_waiting_on_job_lock():
    now = time.monotonic()
    reason = main.App.stall_reason(stall_app(waiting={1: now - 60}, holder=("Thread-9", now - 70)))
    assert "job_lock" in reason and "Thread-9" in reason
    assert main.App.stall_reason(stall_app(waiting={1: now - 2})) is None


def test_waiting_for_job_lock_is_tracked_and_logged():
    started = threading.Event()
    app = SimpleNamespace(job_lock=threading.Lock(), job_waiting={}, job_holder=None)
    app._handle_new_clipboard_text_locked = Mock(return_value=True)
    app.job_lock.acquire()  # some other copy is still being started
    result = []
    # daemon: if an assertion fails below, the blocked worker must not keep pytest alive
    worker = threading.Thread(
        target=lambda: (started.set(), result.append(main.App.handle_new_clipboard_text(app, "text"))), daemon=True)
    worker.start()
    try:
        assert started.wait(2) and wait_for(lambda: app.job_waiting)
        assert wait_for(lambda: "JOB waiting for the previous start" in log_text())
    finally:
        app.job_lock.release()
    worker.join(5)
    assert result == [True] and not app.job_waiting and app.job_holder is None
    assert "JOB lock acquired after waiting" in log_text()
    assert not app.job_lock.locked()  # released again


def test_watchdog_dumps_all_threads_once_for_an_extra_stall_then_reports_it_cleared(monkeypatch):
    monkeypatch.setattr(main, "WATCHDOG_POLL_SECONDS", 0.05)
    answers = iter(["typing job stuck 99s inside 'Word write'"] * 3 + [None] * 1000)
    stop = main.start_tk_watchdog(Mock(), lambda: next(answers))
    try:
        assert wait_for(lambda: "that stall has cleared" in log_text())
        text = log_text()
    finally:
        # A leaked watchdog thread would outlive the test and, once the temp log
        # path is restored, write its dumps into the developer's real crash.log.
        stop.set()
    assert text.count("WATCHDOG: typing job stuck 99s") == 1  # reported once, not every poll
    assert "--- thread 'tk_watchdog'" in text and "Tk main thread unresponsive" not in text


def test_waiting_for_word_focus_is_logged_as_by_design_and_resume_is_logged(monkeypatch):
    """A job that waits because Word is not in front must leave a trace, so it is never mistaken for a hang."""
    foreground = iter([5, 5, 10])  # two polls on another window, then Word (hwnd 10) is in front
    monkeypatch.setattr(main.win32gui, "IsWindow", lambda hwnd: True)
    monkeypatch.setattr(main.win32gui, "GetForegroundWindow", lambda: next(foreground))
    monkeypatch.setattr(main.win32gui, "GetWindowText", lambda hwnd: "WhatsApp" if hwnd == 5 else "Ans.docx - Word")
    monkeypatch.setattr(main.time, "sleep", lambda seconds: None)
    typer = main.AutoTyper()
    on_status = Mock()
    assert typer._wait_until_ready(10, on_status, None, typer.stop_flag) is True
    on_status.assert_called_once_with("Paused - switch back to Word to resume typing.")
    text = log_text()
    assert "JOB waiting for Word focus (foreground window: 'WhatsApp')" in text
    assert text.count("JOB waiting for Word focus") == 1  # announced once, not per poll
    assert "JOB resumed after" in text and "waiting for Word focus" in text


def test_no_focus_wait_means_no_focus_log_lines(monkeypatch):
    monkeypatch.setattr(main.win32gui, "IsWindow", lambda hwnd: True)
    monkeypatch.setattr(main.win32gui, "GetForegroundWindow", lambda: 10)
    monkeypatch.setattr(main.win32gui, "GetWindowText", lambda hwnd: "Ans.docx - Word")
    typer = main.AutoTyper()
    assert typer._wait_until_ready(10, Mock(), None, typer.stop_flag) is True
    assert "Word focus" not in log_text()


def test_gui_thread_probe_returns_a_readable_state():
    state = main.describe_gui_thread()
    assert state.startswith("GUI thread:") and "foreground window" in state
