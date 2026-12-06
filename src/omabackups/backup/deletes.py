"""Deletes never hold the copying up (D71).

After a big system update (6 Dec 2026: 272,129 deletes) the server deleted
file after file for minutes before anything was copied. Now:
- a deleted folder goes as one entry, not every file in it (compress);
- moves, and deletes that touch anything being sent, go first; every other
  delete runs on the server while the files are sent (split, Alongside);
  the restore point waits for both;
- what a backup is sending is noted before it starts (inflight), so a
  backup that carries on from a cut-off one deletes what that one sent and
  no longer exists: nothing stray stays in the backup.
"""

import json
import os
import threading

from omabackups.backup import todo
from omabackups.core.state import write_atomic


def compress(ops: list) -> list:
    """Drop the deletes inside a folder that's deleted later (it goes whole).
    Not past a move into that folder: the move needs the place empty."""
    out, gone = [], set()             # folders deleted later on (walking back)
    for op in reversed(ops):
        if op[0] == "delete":
            if not _under(op[1], gone):
                out.append(op)
            gone.add(op[1])
        else:
            gone = {g for g in gone if g not in (op[1], op[2]) and not _under(op[1], {g})
                    and not _under(op[2], {g})}
            out.append(op)
    return out[::-1]


def _under(path: str, folders: set) -> bool:
    """path is inside one of folders (not one of them itself)."""
    parts = path.split("/")
    return any("/".join(parts[:n]) in folders for n in range(1, len(parts)))


def split(plan) -> tuple[list, list]:
    """(first, alongside). First, in order: moves, and deletes of anything
    being sent, of a folder above something being sent or moved, or of
    anything moved or inside it. Every other delete can run while the files
    go: deleting pkg/old.so while pkg/new.so is sent is fine (the files list
    doesn't go into folders; a folder in it only has its details set)."""
    sent = set(plan.files) | set(plan.ranges)
    moved = set()
    for op in plan.ops:
        if op[0] == "rename":
            moved |= {op[1], op[2]}
    above = {"/".join(p.split("/")[:n]) for p in sent | moved for n in range(1, p.count("/") + 1)}
    first, alongside = [], []
    for op in plan.ops:
        free = op[0] == "delete" and op[1] not in sent and op[1] not in moved and op[1] not in above \
            and not _under(op[1], moved)
        (alongside if free else first).append(op)
    return first, alongside


class Alongside:
    """The free deletes of every part, on the server, while the files go."""

    def __init__(self, sender, work: dict):
        self.error = None
        self.thread = threading.Thread(target=self._run, args=(sender, work), daemon=True)
        if any(work.values()):
            self.thread.start()

    def _run(self, sender, work: dict) -> None:
        try:
            for part, ops in work.items():
                if ops:
                    sender.remove(part, ops)
        except BaseException as exc:  # noqa: BLE001  (said when the copying is done)
            self.error = exc

    def wait(self) -> None:
        if self.thread.is_alive() or self.thread.ident:
            self.thread.join()
        if self.error:
            raise self.error


def _inflight(part: str):
    return todo.folder(part) / "inflight.json"


def note_inflight(part: str, plan) -> None:
    """What this backup puts on the server for this part (added to what a
    cut-off one put there before, until a backup finishes)."""
    sent = set(plan.files) | set(plan.ranges) | {op[2] for op in plan.ops if op[0] == "rename"}
    try:
        sent |= set(json.loads(_inflight(part).read_text()))
    except (OSError, ValueError):
        pass
    todo.folder(part).mkdir(parents=True, exist_ok=True)
    write_atomic(_inflight(part), json.dumps(sorted(sent)).encode(), 0o600)


def strays(part: str, snapshot: str, ops: list) -> list:
    """What a cut-off backup sent that no longer exists (followed through
    this backup's moves): deleted at the end."""
    try:
        sent = json.loads(_inflight(part).read_text())
    except (OSError, ValueError):
        return []
    out = []
    for path in sent:
        now = todo.where_now(path, ops)
        if now and not os.path.lexists(os.path.join(snapshot, now)):
            out.append(["delete", now])
    return out


def finished(part: str) -> None:
    _inflight(part).unlink(missing_ok=True)
