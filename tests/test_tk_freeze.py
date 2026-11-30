"""A stuck Tk main loop must not stop typing, sending or receiving.

crash.log (2026-11-30 13:11, receiver): the typing thread was blocked in
on_progress -> root.after(), and every network loop in a Tk variable read,
while the main thread sat in mainloop. These tests make the main thread busy
(it cannot service Tk) and check the background threads carry on.
"""
import threading
import time
import tkinter as tk
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import main


@pytest.fixture(scope="module")
def safe_root():
    """One Tk root for the whole module. Creating Tk repeatedly under pytest's
    default fd-level output capture fails intermittently ("Can't find a usable
    tk.tcl": Tcl's script reads collide with the captured file descriptors);
    the same code passes every time with -s or --capture=sys."""
    root = main.SafeTk()
    root.withdraw()
    yield root
    root.destroy()


def in_thread(fn):
    """Runs fn in a daemon thread; returns (seconds it took, its result), or None if it never finished."""
    out = {}

    def run():
        start = time.perf_counter()
        out["result"] = fn()
        out["seconds"] = time.perf_counter() - start

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, out


def test_plain_tk_calls_block_a_background_thread_while_the_main_thread_is_busy(safe_root):
    """Documents the problem this fixes (if Tk ever stops doing this, the fix is no longer needed).
    Uses the base tkinter implementations directly, i.e. what the app did before SafeTk."""
    plain_var = tk.StringVar(master=safe_root, value="x")  # an ordinary, non-mirrored variable
    seen = {}

    def busy_callback():
        """The main thread is inside mainloop but stuck in a long callback (as in the freeze)."""
        seen["var_thread"], seen["var"] = in_thread(lambda: tk.Variable.get(plain_var))
        seen["after_thread"], seen["after"] = in_thread(lambda: tk.Tk.after(safe_root, 0, lambda: None))
        time.sleep(0.5)
        seen["finished_while_busy"] = ("seconds" in seen["var"], "seconds" in seen["after"])
        safe_root.after(50, safe_root.quit)

    safe_root.after(0, busy_callback)
    safe_root.mainloop()
    seen["var_thread"].join(5)
    seen["after_thread"].join(5)
    assert seen["finished_while_busy"] == (False, False)  # both waited for the main thread...
    assert seen["var"]["seconds"] >= 0.4 and seen["var"]["result"] == "x"  # ...and only then got their answer
    assert seen["after"]["seconds"] >= 0.4


def test_after_from_a_thread_returns_at_once_and_runs_when_the_main_loop_is_back(safe_root):
    ran = []
    thread, out = in_thread(lambda: safe_root.after(0, ran.append, "status"))
    time.sleep(0.3)  # main thread busy
    assert out.get("seconds", 99) < 0.2 and out["result"] is None
    assert ran == []  # queued, not run on the wrong thread
    deadline = time.time() + 3
    while not ran and time.time() < deadline:
        safe_root.update()
        time.sleep(0.02)
    assert ran == ["status"]


def test_after_on_the_main_thread_behaves_as_before(safe_root):
    ran = []
    after_id = safe_root.after(10, ran.append, 1)
    assert isinstance(after_id, str)  # tick() style callers still get an id
    deadline = time.time() + 3
    while not ran and time.time() < deadline:
        safe_root.update()
        time.sleep(0.02)
    assert ran == [1]


def test_one_failing_queued_call_does_not_stop_the_rest(safe_root, monkeypatch):
    ran = []
    monkeypatch.setattr(safe_root, "report_callback_exception", Mock())
    thread, _ = in_thread(lambda: (safe_root.after(0, lambda: 1 / 0), safe_root.after(0, ran.append, "after the error")))
    thread.join(2)
    deadline = time.time() + 3
    while not ran and time.time() < deadline:
        safe_root.update()
        time.sleep(0.02)
    assert ran == ["after the error"]
    safe_root.report_callback_exception.assert_called_once()


def test_mirrored_variables_read_without_waiting_for_tk(safe_root):
    text = main.MirroredStringVar(master=safe_root, value="lan")
    number = main.MirroredIntVar(master=safe_root, value=80)
    thread, out = in_thread(lambda: (text.get(), number.get()))
    time.sleep(0.3)  # main thread busy
    assert out.get("seconds", 99) < 0.2 and out["result"] == ("lan", 80)

    text.set("internet")  # changes on the main thread are seen by the next background read
    number.set(300)
    thread, out = in_thread(lambda: (text.get(), number.get()))
    thread.join(2)
    assert out["result"] == ("internet", 300)


def test_mirrored_variable_keeps_the_last_good_value_for_an_invalid_entry(safe_root):
    size = main.MirroredIntVar(master=safe_root, value=14)
    safe_root.globalsetvar(size._name, "")  # e.g. the user cleared the font-size box
    thread, out = in_thread(size.get)
    thread.join(2)
    assert out["result"] == 14
    with pytest.raises(tk.TclError):
        size.get()  # on the main thread the real error is still raised, as before


def test_typing_continues_while_the_tk_main_loop_is_stuck(safe_root):
    """The receiver incident: words must keep arriving while Tk cannot run anything."""
    statuses = []
    app = SimpleNamespace(root=safe_root, status_label=SimpleNamespace(config=lambda **kw: statuses.append(kw["text"])))

    class Board:
        def __init__(self):
            self.words = []

        def append(self, text):
            self.words.append(text)

        def set_status(self, *args):
            pass

        def has_text(self):
            return False

    board = Board()
    typer = main.AutoTyper()
    typer.start(main.tokenize(" ".join(f"w{i}" for i in range(40))), 300, Mock(),
                lambda done, total: main.App.on_progress(app, done, total), Mock(), None, "Consolas", 14, False, board=board)
    time.sleep(1.5)  # the main thread is "stuck" here: it never services Tk
    typed_while_stuck = len(board.words)
    typer.stop_and_wait(3)
    assert typed_while_stuck >= 4, f"only {typed_while_stuck} words arrived while Tk was stuck"
    assert statuses == []  # the label updates wait for the main loop...
    deadline = time.time() + 3
    while not statuses and time.time() < deadline:
        safe_root.update()
        time.sleep(0.02)
    assert statuses and statuses[-1].startswith("Typing...")  # ...and are applied once it is back


def test_tray_exit_does_not_touch_tk_and_leaves_even_if_tk_never_answers(monkeypatch):
    timers = []

    class FakeTimer:
        def __init__(self, seconds, function, args=()):
            self.seconds, self.function, self.args, self.daemon = seconds, function, args, False
            timers.append(self)

        def start(self):
            self.started = True

    monkeypatch.setattr(main.threading, "Timer", FakeTimer)
    app = SimpleNamespace(tray_icon=Mock(), root=Mock(), exit_app=Mock())
    main.App.request_exit(app)
    app.tray_icon.stop.assert_called_once()  # the icon goes away at once
    app.root.after.assert_called_once_with(0, app.exit_app)  # queued, not run on the tray thread
    app.exit_app.assert_not_called()
    (timer,) = timers
    assert timer.started and timer.daemon
    assert (timer.seconds, timer.function, timer.args) == (main.EXIT_GRACE_SECONDS, main.os._exit, (0,))
