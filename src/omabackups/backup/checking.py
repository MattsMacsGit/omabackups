"""Step 2 of a backup (backup/run.py): check first. For each part a fresh
read-only snapshot, then the everyday mix if the last backup finished and
the skip list hasn't changed, else a full check; the size. Back up now
after the away question carries on from that check instead (D68)."""

import time
from contextlib import ExitStack

from omabackups.backup import check, deletes, full, reuse, skips, todo, waiting
from omabackups.backup.changes import plan as change_plan
from omabackups.backup.job import Job
from omabackups.backup.source import Snapshots, parts


def check_parts(job: Job, source, stack: ExitStack) -> None:
    """Check first: snapshots and change lists for every part, and the size.
    Back up now after the away question carries on from that check (D68)."""
    job.progress("check")
    kept = waiting.take(job) if job.anyway and not job.dry_run else None
    for part in (source.parts() if source else parts()):
        job.progress("check", part.name)
        job.sender.report = lambda fields, name=part.name: job.progress("check", name, **fields)
        skip = skips.for_part(part.name)
        job.fingerprints[part.name] = skip.fingerprint()
        needed, left_out, started = job.needed, len(job.left_out), time.monotonic()
        check_part(job, part, skip, source, stack, kept)
        job.logger.info("time: checking %s took %.0f s", part.name, time.monotonic() - started)
        job.part_needed[part.name] = job.needed - needed
        job.part_left_out[part.name] = job.left_out[left_out:]


def check_part(job: Job, part, skip, source, stack: ExitStack, kept: dict | None) -> None:
    snaps = None
    if part.btrfs:
        snaps = stack.enter_context(source.snapshots(part) if source else Snapshots(part.device))
        job.opened[part.name] = snaps
    if kept and waiting.use(job, part, skip, snaps, kept):
        job.logger.info("%s: carrying on from the check before the away question", part.name)
        return
    if not part.btrfs:
        job.work.append((part, skip, None, None))
        size, job.manifests[part.name] = check.folder_changes(
            part.mount, job.record.get("manifests", {}).get(part.name, {}))
        job.needed += size
        job.folder_sizes[part.name] = size
        return
    new = fresh_snapshot(job, part, skip, snaps)
    if everyday(job, part.name, snaps):
        plan = everyday_plan(job, part, skip, snaps, new)
    elif carries_on(job, part.name, snaps):
        job.logger.info("%s: the last backup didn't finish: carrying on from what changed since "
                        "the last one that did", part.name)
        plan = everyday_plan(job, part, skip, snaps, new)
        plan.ops += deletes.strays(part.name, str(new), plan.ops)     # what it sent, now gone
    else:
        plan = full_plan(job, part, skip, snaps, new)
    job.work.append((part, skip, new, plan))


def fresh_snapshot(job: Job, part, skip, snaps):
    # A stopped backup is killed, so it never tidies up: its snapshot stayed
    # for good. Only the "since" one and an unfinished full backup's are
    # needed (D49); this run's comes next.
    still_used = {job.since.get(part.name), full.keep(part.name)}
    for name in snaps.names():
        if name.startswith(f"{part.name}-") and name not in still_used:
            snaps.drop(name)
    new = snaps.take(part, job.run)
    job.made[part.name] = new.name
    job.left_out += [f"{part.mount.rstrip('/')}/{rel}" for rel in snaps.nested(part)
                     if not skip.skipped(rel)]
    return new


def everyday(job: Job, name: str, snaps) -> bool:
    """The everyday mix: the last backup finished, its snapshot is still
    here, the skip list is the same, and nothing has to be sent again."""
    return bool(not job.resend and job.record.get("finished") and snaps.exists(job.since.get(name, ""))
                and job.record.get("skips", {}).get(name) == job.fingerprints[name])


def carries_on(job: Job, name: str, snaps) -> bool:
    """D71: the last backup didn't finish (cut off, stopped, out of reach).
    The laptop still has the snapshot of the last one that did, so it works
    out what changed since then by itself, as every day, and sends that:
    what already got there is skipped on the way. Never a whole check over
    the network for it. A first backup's own to-do list carries on (D49)."""
    since = job.since.get(name, "")
    if (job.resend or not since or not snaps.exists(since)
            or job.record.get("skips", {}).get(name) != job.fingerprints[name]):
        return False
    loaded = todo.load(name)
    return not (loaded and todo.fits(loaded[0], job.bid, job.line, job.fingerprints[name])
                and snaps.exists(loaded[0].get("snapshot", "")))


def everyday_plan(job: Job, part, skip, snaps, new):
    plan = change_plan(snaps.dump(job.since.get(part.name, ""), new), new.name, str(new), skip)
    job.needed += check.size_of(plan, str(new))
    # Never send the same data twice (D25), where it can help (D71): the home folder, after a
    # restore, Migrate or an un-skipped folder. An update's system files never match an old point.
    if job.reusing and not job.dry_run and part.name == "home":
        job.needed -= reuse.ask(job.gate, job.bid, job.line, part.name, [],
                                reuse.fresh_files(plan, str(new), _renamed_home(job.server, part.name)))["bytes"]
    return plan


def full_plan(job: Job, part, skip, snaps, new):
    """A full check: once, as a to-do list (D49 C), when the server can;
    None means rsync checks every file as it goes and the size isn't known."""
    old_patterns = job.record.get("skip_patterns", {}).get(part.name)
    if job.reusing and not job.dry_run and old_patterns is not None and old_patterns != skip.patterns:
        folders, files = reuse.unskipped(str(new), old_patterns, skip)
        reuse.ask(job.gate, job.bid, job.line, part.name, folders, files)
    if job.resend or job.gate_version < full.NEEDS_GATE:
        job.known = False
        return None
    listed = full.prepare(part.name, skip, new, snaps, job.sender, job.record, job.bid, job.line,
                          job.fingerprints[part.name], job.logger, save=not job.dry_run)
    if (not job.dry_run and listed.old_snapshot
            and listed.old_snapshot not in (new.name, job.since.get(part.name))):
        snaps.drop(listed.old_snapshot)
    job.needed += sum(size for _, size in listed.items)      # D50: known, so checked
    return listed


def _renamed_home(server: dict, part: str):
    from omabackups.backup.run import renamed_home      # run imports this module
    return renamed_home(server, part)
