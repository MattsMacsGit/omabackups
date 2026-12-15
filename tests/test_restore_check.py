"""D72 (store review): the check before Restore my files has a time limit.
A connection that stays up but sends nothing never leaves it on "Checking"
for ever: it's ended and the restore goes on with the point's sizes."""

import os
import subprocess
import sys
import time

from test_run import world  # noqa: F401  (the fixture)

from omabackups.backup import run
from omabackups.restore import files


class StuckGate:
    """A backup server that answers the connection, then sends nothing."""

    def __init__(self, tmp_path):
        self.script = tmp_path / "stuck-ssh"
        self.script.write_text("#!/bin/sh\nexec sleep 30\n")
        self.script.chmod(0o755)

    def rsh(self):
        return str(self.script)

    def rsync_target(self):
        return "backup-server"

    def rsync_env(self):
        return dict(os.environ)


def test_a_check_that_hangs_is_ended_at_its_time_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(files, "CHECK_LIMIT", 1)
    started = time.monotonic()
    total = files.to_bring(StuckGate(tmp_path), "b1", "p1", "u", tmp_path / "h", "", None, None)
    assert total is None                          # can't say: the point's sizes are used
    assert time.monotonic() - started < 10


def test_stop_ends_a_check_that_hangs(tmp_path):
    started = time.monotonic()
    total = files.to_bring(StuckGate(tmp_path), "b1", "p1", "u", tmp_path / "h", "", None, None,
                           stopping=lambda: True)
    assert total is None and time.monotonic() - started < 10


def test_a_check_that_wont_stop_is_forced(monkeypatch):
    monkeypatch.setattr(files, "END_WAIT", 1)
    stubborn = subprocess.Popen([sys.executable, "-c",
                                 "import signal, time\n"
                                 "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                                 "print('ready', flush=True)\n"
                                 "time.sleep(30)\n"], stdout=subprocess.PIPE)
    stubborn.stdout.readline()                    # it's ignoring Stop from here on
    started = time.monotonic()
    files._end(stubborn)
    assert stubborn.returncode is not None and time.monotonic() - started < 10


def test_out_of_time_the_restore_goes_on_with_the_points_sizes(world, monkeypatch):
    srv, kid, bid, src, box = world
    home = src.root / "home" / "u"
    (home / "Big").mkdir(parents=True)
    (home / "Big/gone.bin").write_bytes(os.urandom(300_000))
    point = run.backup(source=src)["point"]
    (home / "Big/gone.bin").unlink()
    monkeypatch.setattr(files, "CHECK_LIMIT", 0)  # the first check runs out of time at once
    last_check = files.still_missing

    def with_time(*args, **kwargs):               # the last check has its time back (D72.3)
        monkeypatch.setattr(files, "CHECK_LIMIT", 300)
        return last_check(*args, **kwargs)
    monkeypatch.setattr(files, "still_missing", with_time)
    said = []
    monkeypatch.setattr(files, "_say", lambda state: said.append(dict(state)))
    state = files.restore(point, "u", home=home)
    assert state.get("done"), (state.get("error") or {}).get("details")
    assert (home / "Big/gone.bin").stat().st_size == 300_000
    counted = [s for s in said if s.get("step") == "bring"]
    assert counted and counted[-1]["total"]       # a total all the same, from the point's sizes


# D72.3 (store review on #18265): the list of picked folders goes to rsync
# while the limit and Stop are already running. A stuck connection never
# reads it, so a list bigger than a pipe holds (64 KB) used to block first.
LONG = [f"Projects/a-folder-with-a-long-name-{n:06d}" for n in range(20_000)]   # ~1 MB


def ends_within(seconds, job):
    """Run `job` in a thread; its result, or fail if it's still going."""
    import threading
    out = []
    worker = threading.Thread(target=lambda: out.append(job()), daemon=True)
    worker.start()
    worker.join(seconds)
    assert not worker.is_alive(), f"still waiting after {seconds} s"
    return out[0]


def test_a_long_list_doesnt_hold_the_check_past_its_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(files, "CHECK_LIMIT", 1)
    total = ends_within(15, lambda: files.to_bring(StuckGate(tmp_path), "b1", "p1", "u", tmp_path / "h", "",
                                                   LONG, None))
    assert total is None


def test_stop_is_heard_while_the_check_hands_over_a_long_list(tmp_path):
    total = ends_within(15, lambda: files.to_bring(StuckGate(tmp_path), "b1", "p1", "u", tmp_path / "h", "",
                                                   LONG, None, stopping=lambda: True))
    assert total is None


def test_the_last_check_has_a_time_limit_too(tmp_path, monkeypatch):
    monkeypatch.setattr(files, "CHECK_LIMIT", 1)
    missing = ends_within(15, lambda: files.still_missing(StuckGate(tmp_path), "b1", "p1", "u", tmp_path / "h", "",
                                                          LONG, None))
    assert missing is None                        # can't say: never called done


def test_stop_is_heard_while_the_copy_is_stuck(world, tmp_path, monkeypatch):
    srv, kid, bid, src, box = world
    point = run.backup(source=src)["point"]
    stuck = StuckGate(tmp_path)
    monkeypatch.setenv("OMABACKUPS_TEST_RSH", stuck.rsh())   # the connection goes quiet
    monkeypatch.setattr(files, "CHECK_LIMIT", 1)
    asked = time.monotonic() + 4                             # Stop pressed while the copy waits
    state = ends_within(30, lambda: files.restore(point, "u", home=tmp_path / "h", only=LONG,
                                                  stopping=lambda: time.monotonic() > asked))
    assert state.get("stopped") and not state.get("done")


def test_a_last_check_that_cant_finish_is_never_called_done(world, tmp_path, monkeypatch):
    srv, kid, bid, src, box = world
    point = run.backup(source=src)["point"]
    monkeypatch.setattr(files, "still_missing", lambda *a, **k: None)
    state = files.restore(point, "u", home=tmp_path / "h")
    assert not state.get("done") and state["error"]["code"] == "restore-unchecked"
    assert "again" in state["error"]["todo"]


# D72.4 (store review on #18265): the last check counts only when it finished
# cleanly. An answer that wasn't read, or a failed rsync, is "couldn't check",
# never "nothing missing" (empty output used to read as 0 files missing).
def test_an_answer_that_never_finishes_is_not_nothing_missing(monkeypatch):
    monkeypatch.setattr(files, "END_WAIT", 1)
    # rsync is done, but something it started still holds its output open
    result = ends_within(15, lambda: files._dry_run(["sh", "-c", "sleep 30 & exit 0"], dict(os.environ),
                                                    None, lambda: False))
    assert result is None


def test_an_answer_that_cant_be_read_is_not_nothing_missing(monkeypatch):
    real = subprocess.Popen

    class BrokenRead(real):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.stdout.close()                       # reading it now fails

    monkeypatch.setattr(files.subprocess, "Popen", BrokenRead)
    assert files._dry_run(["true"], dict(os.environ), None, lambda: False) is None


def test_a_last_check_that_failed_is_not_nothing_missing(tmp_path):
    class FailingGate(StuckGate):                    # the connection drops: rsync ends with an error
        def __init__(self, tmp_path):
            super().__init__(tmp_path)
            self.script.write_text("#!/bin/sh\nexit 255\n")

    missing = ends_within(15, lambda: files.still_missing(FailingGate(tmp_path), "b1", "p1", "u", tmp_path / "h",
                                                          "", None, None))
    assert missing is None
