"""After a big system update (6 Dec 2026: 558 packages, 267,013 new system
files, 272,129 deletes) the lists for the backup server are over what it
reads in one call (16 MB): they go in parts, through the real gatekeeper."""

import json

from test_run import world  # noqa: F401  (the fixture)

from omabackups.backup import batches, reuse, run
from omabackups.backup.send import Sender

LONG = "usr/lib/python3.14/site-packages/some_package/a/rather/deep/folder/inside/it"
MANY = 200_000                                   # ~ 27 MB as one list, like the update


def test_parts_keep_the_order_and_stay_under_the_limit():
    items = [[f"{LONG}/file{n}.py", n, n * 1000] for n in range(50_000)]
    parts = list(batches.parts(items, limit=1 << 20))
    assert len(parts) > 1 and [i for p in parts for i in p] == items
    assert all(len(json.dumps(p).encode()) <= 1 << 20 for p in parts)
    assert list(batches.parts([["x" * 2_000_000]], limit=1 << 20)) == [[["x" * 2_000_000]]]   # one big item alone
    assert list(batches.parts([])) == []


def opened(world):  # noqa: F811
    job = run.open_backup(lambda *a, **k: None)
    return job


def test_a_reuse_list_over_the_servers_limit_goes_in_parts(world):  # noqa: F811
    job = opened(world)
    files = [[f"{LONG}/file{n}.py", 1234, 1_700_000_000_000_000_000] for n in range(MANY)]
    assert len(json.dumps({"dirs": [], "files": files}).encode()) > 16 << 20   # one call was refused
    try:
        answer = reuse.ask(job.gate, job.bid, job.line, "system", [], files)
    finally:
        job.gate.call("lock", job.bid, job.hold)
    assert answer == {"dirs": 0, "files": 0, "bytes": 0}     # nothing there to reuse, and no refusal


def test_a_deletes_list_over_the_servers_limit_goes_in_parts(world):  # noqa: F811
    srv, kid, bid, src, box = world
    run.backup(source=src)                                   # the working copy exists
    job = opened(world)
    ops = [["delete", f"{LONG}/gone{n}.py"] for n in range(MANY)] + [["delete", "u/notes.txt"]]
    assert len(json.dumps(ops).encode()) > 16 << 20
    try:
        Sender(job.gate, job.bid, job.line).remove("home", ops)
    finally:
        job.gate.call("lock", job.bid, job.hold)
    assert not (box / "current" / job.line / "home/u/notes.txt").exists()   # the last part got there too


def test_a_restore_points_notes_over_the_limit_drop_the_folder_list(world, monkeypatch):  # noqa: F811
    srv, kid, bid, src, box = world
    monkeypatch.setattr(run, "POINT_NOTES", 10)              # as if the changed folders were millions
    assert run.backup(source=src)["point"]                   # the point is made; the Pi measures it whole
