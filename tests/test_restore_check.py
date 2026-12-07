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
    monkeypatch.setattr(files, "CHECK_LIMIT", 0)  # the check runs out of time at once
    said = []
    monkeypatch.setattr(files, "_say", lambda state: said.append(dict(state)))
    state = files.restore(point, "u", home=home)
    assert state.get("done"), (state.get("error") or {}).get("details")
    assert (home / "Big/gone.bin").stat().st_size == 300_000
    counted = [s for s in said if s.get("step") == "bring"]
    assert counted and counted[-1]["total"]       # a total all the same, from the point's sizes
