"""Local Clipboard Auto-Type behaves like a receiver fed by the other laptop."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import main


class Var:
    def __init__(self, value=None):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


@pytest.fixture
def watcher(monkeypatch):
    monkeypatch.setattr(main, "CLIPBOARD_SETTLE_SECONDS", 0)
    foreground = {"board": False}
    monkeypatch.setattr(main, "foreground_is_answer_board", lambda: foreground["board"])
    clipboard = {"text": ""}
    app = SimpleNamespace(
        safe_paste=lambda: clipboard["text"], last_clipboard_text="", clipboard_copy_from_board=False,
        handle_new_clipboard_text=Mock(return_value=True),
        typer=SimpleNamespace(is_running=lambda: True),  # a job is typing or paused
    )
    settler = main.ClipboardSettler()

    def step():
        main.App._clipboard_watch_step(app, settler)

    return app, clipboard, foreground, step


def test_new_copy_replaces_running_job_like_remote_text(watcher):
    app, clipboard, _, step = watcher
    clipboard["text"] = "second answer"
    step()  # first sight: waits to settle
    app.handle_new_clipboard_text.assert_not_called()
    step()
    app.handle_new_clipboard_text.assert_called_once_with("second answer")
    assert app.last_clipboard_text == "second answer"
    step()  # same text again: not retyped
    app.handle_new_clipboard_text.assert_called_once()


def test_copy_made_in_answer_board_is_not_typed_back(watcher):
    app, clipboard, foreground, step = watcher
    foreground["board"] = True
    clipboard["text"] = "whole board text"
    step()
    foreground["board"] = False  # user switched away before it settled
    step()
    step()
    app.handle_new_clipboard_text.assert_not_called()
    assert app.last_clipboard_text == "whole board text"

    clipboard["text"] = "a real new question"  # copied elsewhere: typed
    step()
    step()
    app.handle_new_clipboard_text.assert_called_once_with("a real new question")


def test_failed_start_is_retried(watcher):
    app, clipboard, _, step = watcher
    app.handle_new_clipboard_text.return_value = False
    clipboard["text"] = "answer"
    step()
    step()
    assert app.last_clipboard_text == ""
    app.handle_new_clipboard_text.return_value = True
    step()
    assert app.handle_new_clipboard_text.call_count == 2
    assert app.last_clipboard_text == "answer"


def settings_app(remote_config):
    return SimpleNamespace(
        mode_var=Var("type"), connection_type_var=Var("lan"), file_path_var=Var(""), wpm_var=Var(80),
        font_name_var=Var("Consolas"), font_size_var=Var(14), output_var=Var("word"),
        on_output_change=Mock(), on_mode_change=Mock(), on_connection_type_change=Mock(),
        toggle_watch=Mock(), toggle_remote_watch=Mock(), toggle_send_clipboard_remote=Mock(),
        remote_config=remote_config,
    )


@pytest.mark.parametrize("remote_config", [None, {"secret": "s", "topic": "t"}])
def test_clipboard_auto_type_is_restored_after_restart(remote_config):
    app = settings_app(remote_config)
    main.App.apply_saved_settings(app, {"mode": "type", "output": "web", "clipboard_watch_enabled": True})
    app.toggle_watch.assert_called_once()

    app = settings_app(remote_config)
    main.App.apply_saved_settings(app, {"mode": "type", "clipboard_watch_enabled": False})
    app.toggle_watch.assert_not_called()

    app = settings_app(remote_config)
    main.App.apply_saved_settings(app, {"mode": "send", "clipboard_watch_enabled": True})
    app.toggle_watch.assert_not_called()


# ---- Ctrl+Alt+P pause hotkey ----

class StubTyper:
    def __init__(self, running):
        self.running = running
        self.calls = []

    def is_running(self):
        return self.running

    def pause(self):
        self.calls.append("pause")

    def resume(self):
        self.calls.append("resume")


def pause_app(running):
    app = SimpleNamespace(
        mode_var=Var("type"), typer=StubTyper(running), paused=False, pause_btn=Mock(), status_label=Mock(),
    )
    app.set_paused_state = lambda sp: main.App.set_paused_state(app, sp)
    app.on_pause = lambda: main.App.on_pause(app)
    return app


def test_pause_hotkey_toggles_a_running_job():
    app = pause_app(running=True)
    main.App.handle_pause_hotkey(app)
    assert app.paused and app.typer.calls == ["pause"]
    main.App.handle_pause_hotkey(app)
    assert not app.paused and app.typer.calls == ["pause", "resume"]
    assert app.status_label.config.call_args.kwargs["text"] == "Resumed"


def test_pause_hotkey_with_nothing_typing_says_so_instead_of_staying_silent():
    app = pause_app(running=False)
    main.App.handle_pause_hotkey(app)
    assert not app.paused and app.typer.calls == []
    assert "Nothing is typing" in app.status_label.config.call_args.kwargs["text"]


def test_settled_pause_press_is_logged_and_forwarded(tmp_path, monkeypatch):
    log = tmp_path / "crash.log"
    monkeypatch.setattr(main, "CRASH_LOG_PATH", str(log))
    import threading
    app = SimpleNamespace(hotkey_lock=threading.Lock(), hotkey_seq=3, root=Mock(), handle_pause_hotkey=Mock())
    main.App._hotkey_settle(app, 3, False)
    assert "HOTKEY ctrl+alt+p received" in log.read_text()
    app.root.after.assert_called_once_with(0, app.handle_pause_hotkey)
    # a held key's earlier repeats are dropped without a log line or action
    app.root.after.reset_mock()
    main.App._hotkey_settle(app, 2, False)
    main.App._hotkey_settle(app, 3, True)
    app.root.after.assert_not_called()
    assert log.read_text().count("received") == 1


def test_dead_keyboard_thread_is_reported_once(tmp_path, monkeypatch):
    log = tmp_path / "crash.log"
    monkeypatch.setattr(main, "CRASH_LOG_PATH", str(log))
    monkeypatch.setattr(main, "_hook_problem_logged", False)
    alive = SimpleNamespace(is_alive=lambda: True)
    dead = SimpleNamespace(is_alive=lambda: False)
    monkeypatch.setattr(main.keyboard, "_listener", SimpleNamespace(listening_thread=alive, processing_thread=alive))
    assert main.hotkey_hook_problem() is None
    main.log_still_alive()
    assert "HOTKEY HEALTH" not in log.read_text()
    monkeypatch.setattr(main.keyboard, "_listener", SimpleNamespace(listening_thread=alive, processing_thread=dead))
    assert main.hotkey_hook_problem() == "processing_thread"
    main.log_still_alive()
    main.log_still_alive()
    assert log.read_text().count("HOTKEY HEALTH") == 1
