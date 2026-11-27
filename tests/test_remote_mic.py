import queue
import json
import threading
import time
from collections import OrderedDict
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests

import main
from remote_mic import RemoteMicControls


def command(engine="free", identifier="command-1"):
    return {"kind": "mic-toggle", "engine": engine, "id": identifier, "sent_at": time.time()}


def test_only_enabled_local_tab_receives_commands_and_duplicates_are_ignored():
    controls = RemoteMicControls()
    first, second = queue.Queue(), queue.Queue()
    controls.connect("first", first)
    controls.connect("second", second)
    controls.configure("first", True)
    with pytest.raises(ValueError, match="another"):
        controls.configure("second", True)
    payload = command()
    assert controls.submit(payload) == {"mic_command": "queued"}
    assert controls.submit(payload) == {"mic_command": "duplicate"}
    event, data = first.get_nowait()
    assert event == "mic-command" and data["engine"] == "free"
    assert first.empty() and second.empty()
    controls.disconnect(first)
    with pytest.raises(ValueError, match="enable remote"):
        controls.submit(command(identifier="next"))
    controls.configure("second", True)
    controls.submit(command("paid", "last"))
    assert second.get_nowait()[1]["engine"] == "paid"


@pytest.mark.parametrize("changes", [
    {"engine": "unknown"}, {"id": None}, {"id": []}, {"sent_at": 0},
    {"sent_at": float("nan")}, {"sent_at": time.time() + 1000},
])
def test_invalid_or_stale_commands_cannot_start_a_mic(changes):
    controls = RemoteMicControls()
    events = queue.Queue()
    controls.connect("local", events)
    controls.configure("local", True)
    with pytest.raises(ValueError):
        controls.submit({**command(), **changes})
    assert events.empty()


@pytest.fixture
def lan_mic_receiver(board_server):
    board, _ = board_server
    app = SimpleNamespace(board=board.hub, paused=False, remote_watch_enabled=True,
                          remote_config={"secret": "test-shared-secret"},
                          mode_var=SimpleNamespace(get=lambda: "type"), on_status=Mock())
    app.receive_mic_command = lambda payload: main.App.receive_mic_command(app, payload)
    app.typer = SimpleNamespace(is_running=lambda: False, stop=Mock())
    app.root = Mock()
    app.seen_clear_ids, app.clear_lock = OrderedDict(), threading.Lock()
    app.clear_answer_board = lambda: main.App.clear_answer_board(app)
    app.receive_clear_command = lambda payload: main.App.receive_clear_command(app, payload)
    server = main.LANServer(("127.0.0.1", 0), main.LANRequestHandler)
    server.app_ref = app
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield app, "http://127.0.0.1:" + str(server.server_address[1])
    server.shutdown()
    server.server_close()
    thread.join(timeout=2)


def test_lan_requires_secret_and_receiver_enabled(lan_mic_receiver):
    app, url = lan_mic_receiver
    events = queue.Queue()
    app.board.remote_mic.connect("local", events)
    app.board.remote_mic.configure("local", True)
    payload = {**command(), "secret": "wrong"}
    assert requests.post(url, json=payload).status_code == 403
    assert events.empty()
    payload["secret"] = "test-shared-secret"
    app.remote_watch_enabled = False
    assert requests.post(url, json=payload).status_code == 409
    assert events.empty()
    app.remote_watch_enabled = True
    assert requests.post(url, json=payload).json()["mic_command"] == "queued"
    assert requests.post(url, json=payload).json()["mic_command"] == "duplicate"
    assert events.qsize() == 1


@pytest.mark.parametrize("transport", ["lan", "internet"])
def test_sender_uses_selected_transport_and_one_ordered_queue(transport):
    app = SimpleNamespace(
        mode_var=SimpleNamespace(get=lambda: "send"),
        connection_type_var=SimpleNamespace(get=lambda: transport),
        lan_receiver_ip_var=SimpleNamespace(get=lambda: "192.168.1.15"),
        remote_config={"secret": "test-secret", "topic": "test-topic", "lan_port": 8765},
        send_clipboard_remote_enabled=True, mic_commands=queue.Queue(), on_status=Mock())
    for engine in ("paid", "free", "paid"):
        main.App.send_mic_hotkey(app, engine)
    records = [app.mic_commands.get_nowait() for _ in range(3)]
    assert [record[2]["engine"] for record in records] == ["paid", "free", "paid"]
    assert len({record[2]["id"] for record in records}) == 3
    for url, relay, payload in records:
        assert url == ("http://192.168.1.15:8765/" if transport == "lan" else main.NTFY_BASE_URL + "/test-topic")
        assert relay == (transport == "internet")
        assert payload["secret"] == "test-secret"


def test_mic_hotkeys_per_mode_and_removed_on_exit(monkeypatch):
    add = Mock(side_effect=lambda *args, **kwargs: Mock())
    monkeypatch.setattr(main.keyboard, "add_hotkey", add)
    root = Mock()
    app = SimpleNamespace(mic_hotkeys=[], root=root, send_mic_hotkey=Mock(), local_mic_hotkey=Mock())
    app.send_clear_hotkey, app.local_clear_hotkey = Mock(), Mock()
    main.App.configure_mic_hotkeys(app, "send")
    assert [call.args[0] for call in add.call_args_list] == ["ctrl+alt+o", "ctrl+alt+m", main.CLEAR_HOTKEY]
    for call in add.call_args_list:
        assert call.kwargs["suppress"] and call.kwargs["trigger_on_release"]
    add.call_args_list[0].args[1]()
    assert root.after.call_args.args == (0, app.send_mic_hotkey, "free")
    add.call_args_list[2].args[1]()
    assert root.after.call_args.args == (0, app.send_clear_hotkey)
    send_removers = list(app.mic_hotkeys)

    # Types mode: global shortcuts for this laptop's own board, not swallowed.
    add.reset_mock()
    main.App.configure_mic_hotkeys(app, "type")
    for remove in send_removers:
        remove.assert_called_once()
    assert [call.args[0] for call in add.call_args_list] == ["ctrl+alt+o", "ctrl+alt+m", main.CLEAR_HOTKEY]
    mic_calls, clear_call = add.call_args_list[:2], add.call_args_list[2]
    for call in mic_calls:
        assert not call.kwargs["suppress"] and call.kwargs["trigger_on_release"]
    assert clear_call.kwargs["suppress"] and clear_call.kwargs["trigger_on_release"]  # never reaches Word
    mic_calls[1].args[1]()
    assert root.after.call_args.args == (0, app.local_mic_hotkey, "paid")
    clear_call.args[1]()
    assert root.after.call_args.args == (0, app.local_clear_hotkey)

    type_removers = list(app.mic_hotkeys)
    main.App.configure_mic_hotkeys(app, None)
    assert not app.mic_hotkeys
    for remove in type_removers:
        remove.assert_called_once()


def test_local_mic_hotkey_reaches_enabled_board_tab():
    app = SimpleNamespace(board=SimpleNamespace(remote_mic=RemoteMicControls()), on_status=Mock())
    main.App.local_mic_hotkey(app, "free")  # no tab has remote control on yet
    assert "enable remote mic control" in app.on_status.call_args.args[0]
    events = queue.Queue()
    app.board.remote_mic.connect("tab", events)
    app.board.remote_mic.configure("tab", True)
    main.App.local_mic_hotkey(app, "paid")
    main.App.local_mic_hotkey(app, "paid")
    sent = [events.get_nowait() for _ in range(2)]
    assert [event for event, _ in sent] == ["mic-command", "mic-command"]
    assert [data["engine"] for _, data in sent] == ["paid", "paid"]
    assert sent[0][1]["id"] != sent[1][1]["id"]  # two presses = two toggles


def test_remote_control_setup_requires_local_origin_and_connected_tab(board_server):
    board, url = board_server
    payload = {"client": "test-tab", "enabled": True}
    assert requests.post(url + "/speech/control", json=payload).status_code == 404
    headers = {"X-Board": "1", "Origin": "http://untrusted.example"}
    assert requests.post(url + "/speech/control", json=payload, headers=headers).status_code == 403
    headers["Origin"] = url
    assert requests.post(url + "/speech/control", json=payload, headers=headers).status_code == 409
    events = queue.Queue()
    board.hub.remote_mic.connect("test-tab", events)
    assert requests.post(url + "/speech/control", json=payload, headers=headers).json() == {"enabled": True}
    handler = object.__new__(main.BoardRequestHandler)
    handler.client_address = ("192.168.1.22", 1234)
    handler._json_reply = Mock()
    assert not handler._speech_local_only()


def test_relay_checks_secret_and_deduplicates_mic_commands(monkeypatch):
    class EndTest(BaseException):
        pass

    app = SimpleNamespace(remote_watch_enabled=True,
        connection_type_var=SimpleNamespace(get=lambda: "internet"),
        mode_var=SimpleNamespace(get=lambda: "type"),
        remote_config={"secret": "test-secret", "topic": "test-topic"},
        board=main.BoardHub(), on_status=Mock())
    app.receive_mic_command = lambda payload: main.App.receive_mic_command(app, payload)
    events = queue.Queue()
    app.board.remote_mic.connect("local", events)
    app.board.remote_mic.configure("local", True)
    good = {**command("paid"), "secret": "test-secret"}
    def lines(**kwargs):
        for payload in ({**good, "secret": "wrong"}, good, good):
            yield "data: " + json.dumps({"event": "message", "message": json.dumps(payload)})
        raise EndTest()
    response = Mock()
    response.iter_lines = lines
    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock(return_value=False)
    monkeypatch.setattr(main.requests, "get", Mock(return_value=response))
    monkeypatch.setattr(main.pythoncom, "CoInitialize", lambda: None)
    with pytest.raises(EndTest):
        main.App.remote_watch_loop(app)
    assert events.qsize() == 1
    assert events.get_nowait()[1]["engine"] == "paid"


# Reuse the isolated HTTP server without launching the desktop application.
from test_speech import board_server


# ---- Ctrl+Alt+X: clear the Answer Board (one laptop, and sender -> receiver) ----

def clear_command(**overrides):
    return {"kind": "clear", "id": "clear-1", "sent_at": time.time(), "secret": "test-shared-secret", **overrides}


def single_laptop_app(running):
    return SimpleNamespace(
        board=main.BoardHub(), typer=SimpleNamespace(is_running=lambda: running, stop=Mock()),
        root=Mock(), reset_button_states=Mock(), on_status=Mock())


def test_clear_hotkey_on_one_laptop_empties_board_and_stops_a_running_job():
    app = single_laptop_app(running=True)
    app.board.append("half typed answer")
    app.board.set_status("typing", 3, 10)
    main.App.local_clear_hotkey(SimpleNamespace(clear_answer_board=lambda: main.App.clear_answer_board(app)))
    assert not app.board.has_text()
    assert app.board._status["state"] == "idle"
    app.typer.stop.assert_called_once()
    app.root.after.assert_called_once_with(0, app.reset_button_states)
    app.on_status.assert_called_with("Answer Board cleared.")


def test_clear_with_no_job_running_does_not_touch_the_typer():
    app = single_laptop_app(running=False)
    app.board.append("finished answer")
    main.App.clear_answer_board(app)
    assert not app.board.has_text()
    app.typer.stop.assert_not_called()


@pytest.mark.parametrize("transport", ["lan", "internet"])
def test_sender_queues_clear_on_the_same_ordered_queue_as_mic_commands(transport):
    app = SimpleNamespace(
        mode_var=SimpleNamespace(get=lambda: "send"),
        connection_type_var=SimpleNamespace(get=lambda: transport),
        lan_receiver_ip_var=SimpleNamespace(get=lambda: "192.168.1.15"),
        remote_config={"secret": "test-secret", "topic": "test-topic", "lan_port": 8765},
        send_clipboard_remote_enabled=True, mic_commands=queue.Queue(), on_status=Mock())
    main.App.send_mic_hotkey(app, "free")
    main.App.send_clear_hotkey(app)
    (_, _, mic), (url, relay, clear) = app.mic_commands.get_nowait(), app.mic_commands.get_nowait()
    assert mic["kind"] == "mic-toggle" and clear["kind"] == "clear"
    assert url == ("http://192.168.1.15:8765/" if transport == "lan" else main.NTFY_BASE_URL + "/test-topic")
    assert relay == (transport == "internet")
    assert clear["secret"] == "test-secret" and clear["id"] and abs(clear["sent_at"] - time.time()) < 5


def test_sender_clear_needs_the_send_toggle_and_a_lan_ip():
    app = SimpleNamespace(
        mode_var=SimpleNamespace(get=lambda: "send"), connection_type_var=SimpleNamespace(get=lambda: "lan"),
        lan_receiver_ip_var=SimpleNamespace(get=lambda: ""), remote_config={"secret": "s", "topic": "t"},
        send_clipboard_remote_enabled=False, mic_commands=queue.Queue(), on_status=Mock())
    main.App.send_clear_hotkey(app)
    assert "Enable 'Send Clipboard" in app.on_status.call_args.args[0] and app.mic_commands.empty()
    app.send_clipboard_remote_enabled = True
    main.App.send_clear_hotkey(app)
    assert "LAN IP" in app.on_status.call_args.args[0] and app.mic_commands.empty()


def test_lan_receiver_clears_board_once_and_reports_not_paused(lan_mic_receiver):
    app, url = lan_mic_receiver
    app.board.append("answer to wipe")
    reply = requests.post(url, json=clear_command())
    assert reply.status_code == 200 and reply.json() == {"paused": False, "clear": "done"}
    assert not app.board.has_text()
    app.board.append("a new answer")
    assert requests.post(url, json=clear_command()).json()["clear"] == "duplicate"  # replayed message
    assert app.board.has_text()  # ...must not wipe the new answer


def test_lan_clear_rejects_wrong_secret_stale_and_disabled_receiver(lan_mic_receiver):
    app, url = lan_mic_receiver
    app.board.append("keep me")
    assert requests.post(url, json=clear_command(secret="wrong")).status_code == 403
    stale = requests.post(url, json=clear_command(id="old", sent_at=time.time() - 120))
    assert stale.status_code == 409 and "expired" in stale.json()["error"]
    app.remote_watch_enabled = False
    disabled = requests.post(url, json=clear_command(id="c2"))
    assert disabled.status_code == 409 and "remote trigger" in disabled.json()["error"]
    assert app.board.has_text()


def test_relay_applies_a_fresh_clear_once_and_ignores_wrong_secret_and_stale(monkeypatch):
    class EndTest(BaseException):
        pass

    app = SimpleNamespace(
        remote_watch_enabled=True, connection_type_var=SimpleNamespace(get=lambda: "internet"),
        mode_var=SimpleNamespace(get=lambda: "type"), remote_config={"secret": "test-secret", "topic": "t"},
        board=main.BoardHub(), typer=SimpleNamespace(is_running=lambda: False, stop=Mock()), root=Mock(),
        on_status=Mock(), seen_clear_ids=OrderedDict(), clear_lock=threading.Lock())
    app.clear_answer_board = lambda: main.App.clear_answer_board(app)
    app.receive_clear_command = lambda payload: main.App.receive_clear_command(app, payload)
    app.board.append("old answer")
    good = clear_command(secret="test-secret")
    stale = clear_command(secret="test-secret", id="stale", sent_at=time.time() - 120)

    def lines(**kwargs):
        for payload in ({**good, "secret": "wrong"}, stale):
            yield "data: " + json.dumps({"event": "message", "message": json.dumps(payload)})
        assert app.board.has_text()  # wrong secret and stale clears changed nothing
        yield "data: " + json.dumps({"event": "message", "message": json.dumps(good)})
        assert not app.board.has_text()
        app.board.append("new answer")
        yield "data: " + json.dumps({"event": "message", "message": json.dumps(good)})  # delivered twice
        assert app.board.has_text()
        raise EndTest()

    response = Mock()
    response.iter_lines = lines
    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock(return_value=False)
    monkeypatch.setattr(main.requests, "get", Mock(return_value=response))
    monkeypatch.setattr(main.pythoncom, "CoInitialize", lambda: None)
    with pytest.raises(EndTest):
        main.App.remote_watch_loop(app)


def test_sender_reports_clear_delivery_over_lan_and_relay(monkeypatch):
    app = SimpleNamespace(on_status=Mock())
    post = Mock(return_value=Mock(status_code=200, json=lambda: {"paused": False, "clear": "done"}))
    monkeypatch.setattr(main.requests, "post", post)
    main.App._deliver_command(app, "http://x/", False, clear_command())
    app.on_status.assert_called_with("Sent clear to receiving laptop.")
    main.App._deliver_command(app, "https://ntfy.sh/t", True, clear_command())  # relay: no body to check
    app.on_status.assert_called_with("Sent clear to receiving laptop.")
    post.return_value = Mock(status_code=200, json=lambda: {"paused": False})  # older receiver ignored it
    main.App._deliver_command(app, "http://x/", False, clear_command())
    assert "Update the receiving laptop" in app.on_status.call_args.args[0]
    post.return_value = Mock(status_code=409, json=lambda: {"error": "Enable the remote trigger on the receiving laptop first."})
    main.App._deliver_command(app, "http://x/", False, clear_command())
    assert "remote trigger" in app.on_status.call_args.args[0]
    main.App._deliver_command(app, "http://x/", False, clear_command(sent_at=time.time() - 60))
    assert "expired" in app.on_status.call_args.args[0]
