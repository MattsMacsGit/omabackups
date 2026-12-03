"""D68: Back up now after the away question carries on from the check that
asked it: no new snapshots, no second check, the same backup."""

import json

import pytest
from fake_source import FakeSnapshots
from test_gate_data import tree
from test_run import away_setup, latest, world  # noqa: F401  (world: the fixture)

from omabackups.backup import run, waiting
from omabackups.backup.check import AwayWait
from omabackups.backup.send import Sender
from omabackups.core import config


def counting(monkeypatch):
    """How many snapshots and checks a run makes."""
    seen = {"take": 0, "dump": 0, "check": 0}
    for cls, name in ((FakeSnapshots, "take"), (FakeSnapshots, "dump"), (Sender, "check")):
        real = getattr(cls, name)

        def spy(self, *a, _real=real, _name=name, **k):
            seen[_name] += 1
            return _real(self, *a, **k)
        monkeypatch.setattr(cls, name, spy)
    return seen


def asked(src, monkeypatch, limit_mb=0):
    away_setup(monkeypatch, limit_mb=limit_mb)
    with pytest.raises(AwayWait):
        run.backup(source=src)


def test_a_full_backup_carries_on_from_its_check(world, monkeypatch):  # noqa: F811
    srv, kid, bid, src, box = world
    asked(src, monkeypatch)
    at_check = {k: v for k, v in tree(src.root / "home").items() if not k.startswith("u/.cache")}  # skipped
    (src.root / "home/u/after.txt").write_text("changed after the question")
    seen = counting(monkeypatch)
    run.backup(source=src, anyway=True)                  # "Back up now"
    assert seen == {"take": 0, "dump": 0, "check": 0}    # no new snapshot, no second check
    assert tree(latest(box) / "home") == at_check        # the computer as it was at the check
    run.backup(source=src, anyway=True)                  # the next one (a fresh check) brings the rest
    assert (latest(box) / "home/u/after.txt").read_text() == "changed after the question"


def test_an_everyday_backup_carries_on_from_its_check(world, monkeypatch):  # noqa: F811
    srv, kid, bid, src, box = world
    monkeypatch.setattr(run, "point_name", lambda line, last: f"{line}-2099-01-0{2 if last else 1}-0000")
    run.backup(source=src)                               # at home
    (src.root / "home/u/big.bin").write_bytes(b"x" * 2_000_000)
    asked(src, monkeypatch, limit_mb=1)
    seen = counting(monkeypatch)
    run.backup(source=src, anyway=True)
    assert seen["take"] == 0 and seen["dump"] == 0
    assert (latest(box) / "home/u/big.bin").stat().st_size == 2_000_000
    assert not waiting._file().exists()                  # spent


def test_it_checks_afresh_when_the_kept_check_doesnt_hold(world, monkeypatch):  # noqa: F811
    srv, kid, bid, src, box = world
    asked(src, monkeypatch)
    monkeypatch.setattr(waiting, "MAX_AGE", -1)          # answered too late
    seen = counting(monkeypatch)
    run.backup(source=src, anyway=True)
    assert seen["take"] > 0                              # a fresh snapshot and check


def test_a_changed_skip_list_checks_that_part_afresh(world, monkeypatch):  # noqa: F811
    srv, kid, bid, src, box = world
    asked(src, monkeypatch)
    from omabackups.backup import skips
    real = skips.for_part
    monkeypatch.setattr(skips, "for_part", lambda part: real(part) if part != "home"
                        else skips.Skips(real(part).patterns + ["/u/notes.txt"]))
    seen = counting(monkeypatch)
    run.backup(source=src, anyway=True)
    assert seen["take"] == 1                             # home only
    assert not (latest(box) / "home/u/notes.txt").exists()


def test_wait_then_home_drops_the_kept_check(world, monkeypatch):  # noqa: F811
    srv, kid, bid, src, box = world
    asked(src, monkeypatch)
    parts = json.loads(waiting._file().read_text())["parts"].values()
    kept = {e["snapshot"] for e in parts if "snapshot" in e}
    on_disk = {p.name for p in (src.root / "snaps").iterdir()}
    assert kept and kept <= on_disk                      # kept for the answer
    values = config.load()
    values["away.on"] = False                            # home again
    config.save(values)
    seen = counting(monkeypatch)
    run.backup(source=src)                               # not "anyway": a fresh one
    assert seen["take"] > 0 and not waiting._file().exists()
    assert not kept & {p.name for p in (src.root / "snaps").iterdir()}   # and its snapshots gone
