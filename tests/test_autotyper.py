"""A job that is slow to stop must not keep typing alongside its replacement."""
import threading
from unittest.mock import Mock

import main


class RecordingBoard:
    """Stands in for BoardHub. The first append can be made to block, like a
    Word COM call that hangs for longer than stop_and_wait() will wait."""

    def __init__(self, block_first_append=None):
        self.appended = []
        self.statuses = []
        self.block_first_append = block_first_append
        self.first_append_started = threading.Event()

    def append(self, text):
        self.appended.append(text)
        if self.block_first_append is not None and len(self.appended) == 1:
            self.first_append_started.set()
            assert self.block_first_append.wait(10)

    def set_status(self, state, done=None, total=None):
        self.statuses.append(state)

    def has_text(self):
        return bool(self.appended)


def start(typer, text, board):
    typer.start(
        main.tokenize(text), 300, Mock(), Mock(), Mock(), None, "Consolas", 14, False,
        board=board, board_needs_separator=False,
    )
    return typer.thread


def test_stopped_job_that_is_slow_to_exit_does_not_write_after_its_replacement():
    gate = threading.Event()
    slow_board = RecordingBoard(block_first_append=gate)
    typer = main.AutoTyper()
    old = start(typer, "a1 a2 a3 a4", slow_board)
    assert slow_board.first_append_started.wait(5)  # old job is stuck inside a write

    typer.stop_and_wait(timeout=0.2)  # times out: the old job is still stuck
    assert old.is_alive()
    new_board = RecordingBoard()
    new = start(typer, "b1 b2", new_board)

    gate.set()  # the stuck write finally returns
    old.join(5)
    new.join(5)
    assert not old.is_alive() and not new.is_alive()

    # The old job wrote only what it was already inside, nothing after.
    assert slow_board.appended == ["a1"]
    assert "".join(new_board.appended) == "b1 b2"
    assert new_board.statuses[-1] == "done"


def test_replaced_job_does_not_overwrite_the_shared_board_status():
    gate = threading.Event()
    board = RecordingBoard(block_first_append=gate)
    typer = main.AutoTyper()
    old = start(typer, "a1 a2 a3", board)
    assert board.first_append_started.wait(5)
    typer.stop_and_wait(timeout=0.2)
    new = start(typer, "b1", board)
    gate.set()
    old.join(5)
    new.join(5)
    # Same board for both jobs, as in the app: the replaced job must not
    # report "stopped" over the new job's status.
    assert "stopped" not in board.statuses
    assert board.statuses[-1] == "done"
    assert "".join(board.appended) == "a1b1"


def test_stop_button_still_reports_stopped():
    board = RecordingBoard()
    typer = main.AutoTyper()
    thread = start(typer, " ".join(f"w{i}" for i in range(200)), board)
    typer.stop_and_wait(timeout=3)
    thread.join(3)
    assert not thread.is_alive()
    assert board.statuses[-1] == "stopped"


def test_word_open_retry_gives_up_as_soon_as_job_is_stopped(monkeypatch):
    def broken_dispatch(name):
        raise OSError("Word not ready")

    monkeypatch.setattr(main.win32com.client, "Dispatch", broken_dispatch)
    monkeypatch.setattr(main.time, "sleep", lambda s: None)
    stopped = threading.Event()
    stopped.set()
    assert main.get_word_document("C:/nope/x.docx", timeout=30, should_stop=stopped.is_set) is None
