"""The check a backup made before the away question stopped it (D68).

Back up now (the "anyway" answer) carries on from it: the same snapshots,
the same plans, no second check. The backup is the computer as it was at
the check; whatever changed since goes with the next one (its "since" is
this snapshot). Used only when the answer comes within an hour, no backup
ran in between, the skip list is the same and the snapshots are still
there; any other backup drops it.
"""

import json
import time
from dataclasses import asdict

from omabackups.backup import todo
from omabackups.backup.changes import Plan
from omabackups.backup.full import FullList
from omabackups.backup.onepass import OnePass
from omabackups.core import paths
from omabackups.core.state import write_atomic

MAX_AGE = 3600


def _file():
    return paths.system_state_dir() / "away-check.json"


def save(job) -> None:
    """Keep this run's check (after the away limit stopped it)."""
    kept = {}
    for part, _skip, new, plan in job.work:
        entry = {"fingerprint": job.fingerprints[part.name], "size": job.part_needed.get(part.name, 0),
                 "left_out": job.part_left_out.get(part.name, [])}
        if new is None:
            entry.update(kind="folder", manifest=job.manifests.get(part.name, {}))
        elif isinstance(plan, Plan):
            entry.update(kind="everyday", snapshot=new.name, plan=asdict(plan))
        elif isinstance(plan, FullList):
            entry.update(kind="full", snapshot=new.name, ops=plan.ops, already=plan.already)
        elif isinstance(plan, OnePass):
            entry.update(kind="onepass", snapshot=new.name, onepass={"total": plan.total, "why": plan.why})
        else:
            entry.update(kind="unknown", snapshot=new.name)
        kept[part.name] = entry
    data = {"at": int(time.time()), "last_point": job.record.get("last_point"), "since": job.since,
            "parts": kept}
    write_atomic(_file(), (json.dumps(data) + "\n").encode(), 0o600)


def take(job) -> dict | None:
    """The kept check, if it still holds for this run; it's gone either way."""
    try:
        data = json.loads(_file().read_text())
    except (OSError, ValueError):
        data = None
    clear()
    if (not data or time.time() - data.get("at", 0) > MAX_AGE
            or data.get("last_point") != job.record.get("last_point") or data.get("since") != job.since):
        return None
    return data


def clear() -> None:
    _file().unlink(missing_ok=True)


def use(job, part, skip, snaps, kept: dict) -> bool:
    """This part from the kept check (False: check it afresh)."""
    entry = (kept or {}).get("parts", {}).get(part.name)
    if not entry or entry.get("fingerprint") != job.fingerprints[part.name]:
        return False
    if entry["kind"] == "folder":
        job.work.append((part, skip, None, None))
        job.manifests[part.name] = entry["manifest"]
        job.folder_sizes[part.name] = entry["size"]
    else:
        if snaps is None or not snaps.exists(entry["snapshot"]):
            return False
        if entry["kind"] == "full":
            loaded = todo.load(part.name)
            if not loaded or loaded[0].get("snapshot") != entry["snapshot"]:
                return False
            plan = FullList(loaded[1], entry["ops"], entry["already"])
        elif entry["kind"] == "everyday":
            plan = Plan(**entry["plan"])
        elif entry["kind"] == "onepass":
            plan = OnePass(**entry["onepass"])
            job.known = job.known and bool(plan.total)
        else:
            plan = None
            job.known = False
        new = snaps.path(entry["snapshot"])
        job.made[part.name] = new.name
        job.work.append((part, skip, new, plan))
    job.needed += entry["size"]
    job.left_out += entry.get("left_out", [])
    return True
