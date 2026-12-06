"""D71 (6 Dec 2026, after Omarchy 4.6): a small change goes by its list;
anything else is one regular rsync pass. Every case: the restore point is
exactly the laptop."""

import shutil

import pytest
from test_run import latest, same, world  # noqa: F401  (world: the fixture)

from omabackups.backup import onepass, reuse, run, skips
from omabackups.backup.changes import Plan
from omabackups.backup.send import Sender
from omabackups.core.errors import OmaError


@pytest.fixture
def named(monkeypatch):
    days = iter(f"001-2099-01-{d:02d}-0000" for d in range(1, 29))
    monkeypatch.setattr(run, "point_name", lambda line, last: next(days))


def before(src):
    for n in range(4):
        (src.root / f"system/usr/lib/old/{n}.so").parent.mkdir(parents=True, exist_ok=True)
        (src.root / f"system/usr/lib/old/{n}.so").write_bytes(b"old")


def update(src):
    shutil.rmtree(src.root / "system/usr/lib/old")
    for n in range(4):
        (src.root / f"system/usr/lib/new/{n}.so").parent.mkdir(parents=True, exist_ok=True)
        (src.root / f"system/usr/lib/new/{n}.so").write_bytes(b"new" * (n + 1))
    (src.root / "home/u/notes.txt").write_text("edited")


def test_the_threshold():
    assert not onepass.big(Plan(files=["a"] * 10, ops=[["delete", "b"]] * 10))
    assert onepass.big(Plan(files=["a"] * 30_000, ops=[["delete", "b"]] * 25_000))


def test_a_big_change_goes_in_one_pass(world, monkeypatch, named):  # noqa: F811
    srv, kid, bid, src, box = world
    before(src)
    run.backup(source=src)
    update(src)
    monkeypatch.setattr(onepass, "BIG", 1)
    asked = []
    monkeypatch.setattr(reuse, "ask", lambda *a, **k: asked.append(a[3]) or {"dirs": 0, "files": 0, "bytes": 0})
    done = run.backup(source=src)
    assert done["how"]["system"].startswith("one rsync pass (a big change")
    assert "system" not in asked                             # home's small change still asks (home only)
    same(latest(box), src)                                   # deletes, new and changed files all there


def test_a_backup_that_didnt_finish_goes_in_one_pass_without_a_whole_check(world, monkeypatch, named):  # noqa: F811
    srv, kid, bid, src, box = world
    before(src)
    run.backup(source=src)
    update(src)
    (src.root / "system/etc/brief.tmp").parent.mkdir(parents=True, exist_ok=True)
    (src.root / "system/etc/brief.tmp").write_text("sent, then gone before the next backup")
    real = Sender.everyday

    def send_then_cut(self, part, *a, **k):
        real(self, part, *a, **k)                            # system's files got there...
        raise OmaError("Your backup stopped: nothing moved for 3 minutes.", "", "cut", code="send-stuck")
    monkeypatch.setattr(Sender, "everyday", send_then_cut)
    with pytest.raises(OmaError):
        run.backup(source=src)
    monkeypatch.setattr(Sender, "everyday", real)
    (src.root / "system/etc/brief.tmp").unlink()             # ...then gone from the laptop
    checks = []
    monkeypatch.setattr(Sender, "check", lambda *a, **k: checks.append(a) or ([], [], 0))
    done = run.backup(source=src)
    assert checks == [] and "didn't finish" in done["how"]["system"]
    same(latest(box), src)                                   # no stray brief.tmp: rsync deleted it


def test_a_changed_skip_list_goes_in_one_pass(world, monkeypatch, named):  # noqa: F811
    srv, kid, bid, src, box = world
    run.backup(source=src)
    real = skips.for_part
    monkeypatch.setattr(skips, "for_part", lambda part: real(part) if part != "home"
                        else skips.Skips(real(part).patterns + ["/u/notes.txt"]))
    done = run.backup(source=src)
    assert done["how"]["home"] == "one rsync pass (the skip list changed)"
    assert not (latest(box) / "home/u/notes.txt").exists()   # newly skipped: gone from the backup


def test_reuse_is_only_asked_for_home(world, monkeypatch, named):  # noqa: F811
    srv, kid, bid, src, box = world
    before(src)
    run.backup(source=src)
    update(src)
    asked, real = [], reuse.ask
    monkeypatch.setattr(reuse, "ask", lambda *a, **k: asked.append(a[3]) or real(*a, **k))
    run.backup(source=src)
    assert "system" not in asked
    same(latest(box), src)


def test_the_pass_counts_what_it_deletes_as_movement(world, monkeypatch, named):  # noqa: F811
    srv, kid, bid, src, box = world
    before(src)
    run.backup(source=src)
    update(src)
    monkeypatch.setattr(onepass, "BIG", 1)
    seen = {}
    real = Sender._rsync

    def spy(self, part, source, extra, *a, **k):
        seen.setdefault(part, (extra, k.get("ticks")))
        return real(self, part, source, extra, *a, **k)
    monkeypatch.setattr(Sender, "_rsync", spy)
    run.backup(source=src)
    extra, ticks = seen["system"]
    assert "--delete" in extra and ticks is not None and any(e.startswith("--log-file=") for e in extra)


def test_the_bar_gets_its_total_while_the_pass_already_sends(monkeypatch, tmp_path):
    """A backup that didn't finish: sending starts at once; the total comes a minute in."""
    import time

    from omabackups.backup import send as sending
    reports = []
    sender = Sender.__new__(Sender)
    sender.report = lambda fields: reports.append(dict(fields))
    monkeypatch.setattr(sending.todo, "folder", lambda part: tmp_path / part)

    def rsync(self, part, source, extra, meter=None, base=0, ticks=None):
        time.sleep(0.5)                                      # sending meanwhile
        self.report(meter.snapshot())
    monkeypatch.setattr(Sender, "_rsync", rsync)
    sender.onepass("system", "/nowhere", skips.Skips([]), 0, estimate=lambda: 19_000_000_000)
    assert reports[0]["total"] == 0                          # at first: "so far"
    assert any(r["total"] == 19_000_000_000 for r in reports[1:])
