"""D71 (6 Dec 2026, after Omarchy 4.6): every backup works from the laptop's
own difference since the last finished one, a cut-off one too; reuse for
home only; deleted folders whole; deletes alongside the send."""

import threading

import pytest
from test_run import latest, same, world  # noqa: F401  (world: the fixture)

from omabackups.backup import deletes, reuse, run
from omabackups.backup.changes import Plan
from omabackups.backup.send import Sender
from omabackups.core.errors import OmaError


@pytest.fixture
def named(monkeypatch):
    days = iter(f"001-2099-01-{d:02d}-0000" for d in range(1, 29))
    monkeypatch.setattr(run, "point_name", lambda line, last: next(days))


def test_a_deleted_folder_goes_whole():
    ops = [["delete", "usr/lib/old/a.so"], ["delete", "usr/lib/old/b.so"], ["delete", "usr/lib/old"],
           ["delete", "etc/gone.conf"]]
    assert deletes.compress(ops) == [["delete", "usr/lib/old"], ["delete", "etc/gone.conf"]]


def test_not_past_a_move_into_the_folder():
    ops = [["delete", "d/q"], ["rename", "r", "d/q"], ["delete", "d"]]
    assert deletes.compress(ops) == ops                      # d/q must go before r can move there
    ops = [["rename", "q", "d/q"], ["delete", "d/q"], ["delete", "d"]]
    assert deletes.compress(ops) == [["rename", "q", "d/q"], ["delete", "d"]]


def test_what_touches_the_sending_goes_first_the_rest_alongside():
    plan = Plan(files=["usr/new/a", "home/x"], ops=[["delete", "usr/old"], ["delete", "usr/new"],
                                                    ["rename", "m", "n"], ["delete", "usr/new/b"],
                                                    ["delete", "n/inside"], ["delete", "home/x"]])
    first, alongside = deletes.split(plan)
    assert first == [["delete", "usr/new"], ["rename", "m", "n"], ["delete", "n/inside"], ["delete", "home/x"]]
    assert alongside == [["delete", "usr/old"], ["delete", "usr/new/b"]]


def test_deleting_old_files_next_to_new_ones_runs_alongside():
    """A package update: old files deleted in the folder its new ones go to."""
    plan = Plan(files=["usr/lib/pkg", "usr/lib/pkg/new.so"], ops=[["delete", "usr/lib/pkg/old.so"]])
    assert deletes.split(plan) == ([], [["delete", "usr/lib/pkg/old.so"]])


def an_update(src):
    root = src.root
    for n in range(4):
        (root / f"system/usr/lib/old/{n}.so").parent.mkdir(parents=True, exist_ok=True)
        (root / f"system/usr/lib/old/{n}.so").write_bytes(b"old")


def after_the_update(src):
    import shutil
    root = src.root
    shutil.rmtree(root / "system/usr/lib/old")
    for n in range(4):
        (root / f"system/usr/lib/new/{n}.so").parent.mkdir(parents=True, exist_ok=True)
        (root / f"system/usr/lib/new/{n}.so").write_bytes(b"new" * (n + 1))
    (root / "home/u/notes.txt").write_text("edited")


def test_deletes_run_alongside_and_the_point_is_whole(world, monkeypatch, named):  # noqa: F811
    srv, kid, bid, src, box = world
    an_update(src)
    run.backup(source=src)
    after_the_update(src)
    where = []
    real = Sender.remove
    monkeypatch.setattr(Sender, "remove", lambda self, part, ops: where.append(
        (threading.current_thread() is threading.main_thread(), ops)) or real(self, part, ops))
    run.backup(source=src)
    assert (False, [["delete", "usr/lib/old"]]) in where      # one entry, off the main thread
    same(latest(box), src)


def test_reuse_is_only_asked_for_home(world, monkeypatch, named):  # noqa: F811
    srv, kid, bid, src, box = world
    an_update(src)
    run.backup(source=src)
    after_the_update(src)
    asked, real = [], reuse.ask
    monkeypatch.setattr(reuse, "ask", lambda *a, **k: asked.append(a[3]) or real(*a, **k))
    run.backup(source=src)
    assert "system" not in asked
    same(latest(box), src)


def test_a_cut_off_backup_carries_on_without_a_whole_check_and_leaves_no_strays(world, monkeypatch, named):  # noqa: F811,E501
    """6 Dec 2026: an everyday backup of a big update was cut off."""
    srv, kid, bid, src, box = world
    an_update(src)
    run.backup(source=src)
    after_the_update(src)
    (src.root / "system/etc/brief.tmp").parent.mkdir(parents=True, exist_ok=True)
    (src.root / "system/etc/brief.tmp").write_text("sent, then gone before the next backup")
    real = Sender.everyday

    def send_then_cut(self, part, *a, **k):
        real(self, part, *a, **k)                            # system's files got there...
        raise OmaError("Your backup stopped: nothing moved for 3 minutes.", "", "cut", code="send-stuck")
    monkeypatch.setattr(Sender, "everyday", send_then_cut)
    with pytest.raises(OmaError):
        run.backup(source=src)
    assert run.load_record().get("finished") is False
    monkeypatch.setattr(Sender, "everyday", real)
    (src.root / "system/etc/brief.tmp").unlink()             # ...then gone from the laptop
    checks = []
    monkeypatch.setattr(Sender, "check", lambda *a, **k: checks.append(a) or ([], [], 0))
    run.backup(source=src)
    assert checks == []                                      # no whole check over the network
    same(latest(box), src)                                   # and no stray brief.tmp in the point


def test_a_failed_delete_alongside_fails_the_backup_and_makes_no_point(world, monkeypatch, named):  # noqa: F811
    srv, kid, bid, src, box = world
    an_update(src)
    run.backup(source=src)
    points = sorted(p.name for p in (box / "points").iterdir())
    after_the_update(src)
    real = Sender.remove

    def fails_off_the_main_thread(self, part, ops):
        if threading.current_thread() is not threading.main_thread():
            raise OmaError("The backup server said no.", "", "no", code="gate-refused")
        return real(self, part, ops)
    monkeypatch.setattr(Sender, "remove", fails_off_the_main_thread)
    with pytest.raises(OmaError):
        run.backup(source=src)
    assert sorted(p.name for p in (box / "points").iterdir()) == points


def test_stopped_halfway_through_the_deletes_then_backed_up_again(world, monkeypatch, named):  # noqa: F811
    """Some deletes done on the server, some not, files part-sent: the next
    backup carries on and the restore point is exactly the laptop."""
    import shutil
    srv, kid, bid, src, box = world
    for name in ("a", "b", "c", "d"):
        for n in range(3):
            (src.root / f"system/usr/share/{name}/{n}").parent.mkdir(parents=True, exist_ok=True)
            (src.root / f"system/usr/share/{name}/{n}").write_text(name)
    an_update(src)
    run.backup(source=src)
    for name in ("a", "b", "c", "d"):
        shutil.rmtree(src.root / f"system/usr/share/{name}")
    after_the_update(src)
    real = Sender.remove

    def half_then_stop(self, part, ops):
        if threading.current_thread() is not threading.main_thread() and len(ops) > 1:
            real(self, part, ops[: len(ops) // 2])               # half the deletes got done...
            raise OmaError("Your backup stopped.", "", "stopped", code="send-stuck")
        return real(self, part, ops)
    monkeypatch.setattr(Sender, "remove", half_then_stop)
    with pytest.raises(OmaError):
        run.backup(source=src)
    monkeypatch.setattr(Sender, "remove", real)
    run.backup(source=src)                                       # ...the next one finishes the job
    same(latest(box), src)
    assert not (latest(box) / "system/usr/share/a").exists()
