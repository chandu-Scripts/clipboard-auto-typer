"""Only one copy of the app runs at a time: a newer copy replaces the old one.

How it works (all Windows kernel objects, scoped to the logged-in session):
  - a named mutex says "an instance is running";
  - starting a second copy sets a named event that the running copy listens
    for, so it can exit politely (tray icon removed, servers closed);
  - if it hasn't gone after a few seconds (a frozen app can't listen), the old
    process is killed - but only after checking, via the PID file, that the
    PID still belongs to the very process that wrote it, so a recycled PID is
    never killed by mistake.
"""
import json
import os
import threading

import win32api
import win32event
import win32process

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
PROCESS_TERMINATE = 0x0001
SYNCHRONIZE = 0x00100000
_ACQUIRED = (win32event.WAIT_OBJECT_0, win32event.WAIT_ABANDONED)  # abandoned = old owner died


def _creation_time(handle):
    return win32process.GetProcessTimes(handle)["CreationTime"].isoformat()


class SingleInstance:
    def __init__(self, name, pid_path, polite_wait_seconds=3.0, kill_wait_seconds=5.0):
        self.pid_path = pid_path
        self.polite_wait = polite_wait_seconds
        self.kill_wait = kill_wait_seconds
        self._mutex = win32event.CreateMutex(None, False, f"Local\\{name}.lock")
        # Manual reset: stays set until the new owner resets it, so a copy
        # that is still starting up cannot miss the request.
        self._quit_event = win32event.CreateEvent(None, True, False, f"Local\\{name}.quit")
        self._owner = False

    def acquire(self):
        """True once this process is the only instance, replacing a running
        one if needed. False if the old one could not be removed."""
        if self._try_lock(0):
            return self._become_owner()
        win32event.SetEvent(self._quit_event)  # polite request to exit
        if self._try_lock(self.polite_wait):
            return self._become_owner()
        self._kill_recorded_process()  # it did not listen: frozen
        if self._try_lock(self.kill_wait):
            return self._become_owner()
        return False

    def _try_lock(self, seconds):
        result = win32event.WaitForSingleObject(self._mutex, int(seconds * 1000))
        return result in _ACQUIRED

    def _become_owner(self):
        self._owner = True
        win32event.ResetEvent(self._quit_event)  # the request was for the old copy
        self._write_pid_file()
        return True

    def watch_for_replacement(self, on_replace):
        """Calls on_replace() (on a background thread) when a newer copy asks
        this one to exit."""
        def watch():
            win32event.WaitForSingleObject(self._quit_event, win32event.INFINITE)
            on_replace()

        threading.Thread(target=watch, name="single_instance_watch", daemon=True).start()

    def release(self):
        if self._owner:
            try:
                os.remove(self.pid_path)
            except OSError:
                pass
            try:
                win32event.ReleaseMutex(self._mutex)
            except Exception:
                pass  # released by another thread's exit; the OS frees it with the process
            self._owner = False

    def _write_pid_file(self):
        handle = win32api.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, os.getpid())
        try:
            record = {"pid": os.getpid(), "created": _creation_time(handle)}
        finally:
            win32api.CloseHandle(handle)
        tmp = self.pid_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(record, f)
        os.replace(tmp, self.pid_path)

    def _kill_recorded_process(self):
        try:
            with open(self.pid_path, encoding="utf-8") as f:
                record = json.load(f)
            pid, created = int(record["pid"]), record["created"]
        except (OSError, ValueError, KeyError, TypeError):
            return False
        if pid == os.getpid():
            return False
        try:
            handle = win32api.OpenProcess(
                PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_TERMINATE | SYNCHRONIZE, False, pid
            )
        except Exception:
            return False  # already gone (or not ours to touch)
        try:
            if _creation_time(handle) != created:
                return False  # that PID now belongs to some other program
            win32process.TerminateProcess(handle, 1)
            win32event.WaitForSingleObject(handle, int(self.kill_wait * 1000))
            return True
        except Exception:
            return False
        finally:
            win32api.CloseHandle(handle)
