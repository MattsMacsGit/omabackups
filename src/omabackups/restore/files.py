"""Restore my files (D37, as 1.x): bring the home folder back from a restore
point, never overwriting a file that's newer here (changed since).

Root jobs `restore-files-start` / `restore-files-stop` start and stop a
service (omabackups-restore, made with systemd-run). Stopped part-way, it
carries on later: whatever is already back is skipped.
State: /run/omabackups/restore.json (point, running, done, error, and how
it's going as a backup says it, D63: step list|bring, percent, sent, total,
speed, left).
"""

import json
import os
import pwd
import re
import select
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from omabackups.backup import run
from omabackups.backup.skips import Skips
from omabackups.core import log, paths
from omabackups.core.errors import OmaError
from omabackups.core.state import write_atomic
from omabackups.root import keys
from omabackups.where import location

UNIT = "omabackups-restore"


USER = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")


def plan_file() -> Path:
    """What Migrate asked for (the old user name, just the picked folders)."""
    return paths.system_run_dir() / "restore-plan.json"


def state_file() -> Path:
    return paths.system_run_dir() / "restore.json"


def already_here(home: Path, folders: list[str]) -> list[str]:
    """Folders coming back that already have something in them here (a working
    clone in ~/src, say): old files would be added beside it (1.x test, 5 Nov)."""
    out = []
    for f in folders:
        p = home / f
        try:
            if p.is_dir() and not p.is_symlink() and any(p.iterdir()):
                out.append(f)
        except OSError:
            pass
    return out


def current() -> dict:
    try:
        return json.loads(state_file().read_text())
    except (OSError, ValueError):
        return {}


def _say(state: dict) -> None:
    write_atomic(state_file(), (json.dumps(state) + "\n").encode(), 0o644)


def start_job(request: dict) -> dict:
    point = str(request.get("point", ""))
    if not run.thinning.NAME.match(point):
        raise OmaError("That isn't a restore point.", code="bad-request")
    from_user = str(request.get("from_user") or "")
    if from_user and not USER.match(from_user):
        raise OmaError("That user name can't be used.", code="bad-request")
    only = request.get("only")
    if only is not None:
        only = [str(p).removeprefix("~/") for p in only if isinstance(p, str)]
        only = [p for p in only if p and ".." not in p.split("/") and not p.startswith("/")]
    leave_out = clean_leave_out(request.get("leave_out"))
    from omabackups.restore import later
    known = set(later.system_paths())
    leave_out_system = [p for p in request.get("leave_out_system") or [] if p in known]
    total = request.get("total")             # Choose what comes back's own (D63)
    total = total if isinstance(total, int) and not isinstance(total, bool) and total > 0 else None
    stop_job({})
    write_atomic(plan_file(), json.dumps({"point": point, "from_user": from_user, "only": only,
                                          "leave_out": leave_out, "leave_out_system": leave_out_system,
                                          "total": total}).encode(), 0o600)
    subprocess.run(["systemd-run", f"--unit={UNIT}", "--collect", "--quiet",
                    "--property=KillMode=mixed", sys.executable, "-m", "omabackups",
                    "restore-run", point, run.linked_user()], check=False, capture_output=True)
    return {"started": point}


def clean_leave_out(rules) -> list[str]:
    """D52: Choose what comes back's "leave in the backup" list, as skip rules
    relative to the home folder ("/Videos", ".cache", "!/Videos/keep")."""
    out = []
    for rule in rules if isinstance(rules, list) else []:
        body = str(rule).removeprefix("!")
        if isinstance(rule, str) and rule and len(rule) < 1000 and "\n" not in rule \
                and not body.startswith("-") and ".." not in body.split("/"):
            out.append(rule)
    return out


def stop_job(request: dict) -> dict:
    subprocess.run(["systemctl", "stop", f"{UNIT}.service"], check=False, capture_output=True)
    return {"stopped": True}


def command(gate, bid: str, point: str, user: str, home: Path, from_user: str = "",
            only: list[str] | None = None, leave_out: list[str] | None = None) -> list[str]:
    """rsync from the restore point's copy of a home folder into this user's.
    --ignore-existing: a file that's here is never touched (1.x, audit 1.9). `from_user`: the
    name it had there (1.x lesson: never assume it's the same on a new install);
    `only`: just these (relative paths), as Migrate's "Your files" picks them;
    `leave_out`: what Choose what comes back left in the backup (D52)."""
    owner = []
    if os.geteuid() == 0:                 # as root: the files become this user's
        entry = pwd.getpwnam(user)
        owner = [f"--chown={entry.pw_uid}:{entry.pw_gid}", "--numeric-ids"]
    return ["rsync", "-aHAX", "--ignore-existing", "--info=progress2", "--no-inc-recursive", *owner,
            # --files-from switches off going into folders: -r puts it back
            # (stage 8 lesson: it made empty folders and said "done").
            *(["--files-from=-", "--from0", "-r"] if only is not None else []),
            *Skips(leave_out or []).rsync_rules(),
            "-e", gate.rsh(), f"--rsync-path=fetch {bid} {point} home/{from_user or user}",
            f"{gate.rsync_target()}:home/", f"{home}/"]


TOTAL = re.compile(rb"Total transferred file size: ([\d,]+)")
CHECK_LIMIT = 300      # D72: seconds for the check (a whole laptop takes about 2 min)
END_WAIT = 20          # D72: seconds a stopped check gets before it's forced


def _end(proc: subprocess.Popen) -> None:
    """Stop a check for sure (D72): asked first, forced if it doesn't go."""
    proc.terminate()
    try:
        proc.wait(timeout=END_WAIT)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


def _feed(proc: subprocess.Popen, only: list[str] | None) -> None:
    """Hand rsync the picked folders in the background (D72.3): a connection
    that's stuck never reads them, and nothing may wait on that before the
    time limit and Stop can act. Stopped, the pipe just closes."""
    if only is None:
        return

    def write():
        try:
            proc.stdin.write(b"\0".join(p.encode() for p in only) + b"\0")
            proc.stdin.close()
        except (OSError, ValueError):            # rsync ended or was stopped
            pass
    threading.Thread(target=write, daemon=True).start()


def _dry_run(args: list[str], env: dict, only: list[str] | None, stopping) -> tuple[bytes, int] | None:
    """A check (rsync -n): its output and exit code, or None when it was
    stopped, ran out of its CHECK_LIMIT (D72), or its answer wasn't read
    in full (D72.4: never taken as an empty answer)."""
    proc = subprocess.Popen(args, stdin=subprocess.PIPE if only is not None else subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env)
    _feed(proc, only)
    out = []

    def read():
        try:
            out.append(proc.stdout.read())
        except (OSError, ValueError):
            pass                       # nothing appended: the answer wasn't read
    reader = threading.Thread(target=read, daemon=True)
    reader.start()                     # read as it comes: a long answer never fills the pipe
    deadline = time.monotonic() + CHECK_LIMIT
    while proc.poll() is None:
        if stopping() or time.monotonic() >= deadline:
            if not stopping():
                log.get("restore").warning("a check took over %s s: it was ended", CHECK_LIMIT)
            _end(proc)
            return None
        time.sleep(0.5)
    reader.join(END_WAIT)
    if reader.is_alive() or not out:   # D72.4: an answer not read in full is no answer
        log.get("restore").warning("a check's answer couldn't be read in full (exit %s)", proc.returncode)
        return None
    return out[0], proc.returncode


def to_bring(gate, bid: str, point: str, user: str, home: Path, from_user: str,
             only: list[str] | None, leave_out: list[str] | None, stopping=lambda: False) -> int | None:
    """D63: the bytes still to come back (a dry run: what isn't here yet), as
    the backup's check finds what it will send; None if it can't say, or
    can't say in time (D72)."""
    check = [a for a in command(gate, bid, point, user, home, from_user, only, leave_out)
             if not a.startswith("--info=")]
    check[1:1] = ["-n", "--stats"]
    result = _dry_run(check, gate.rsync_env(), only, stopping)
    if result is None:                 # D72: the restore goes on with the point's sizes
        return None
    output, code = result
    found = TOTAL.search(output)
    return int(found.group(1).replace(b",", b"")) if found and code in (0, 24) else None


def still_missing(gate, bid: str, point: str, user: str, home: Path, from_user: str,
                  only: list[str] | None, leave_out: list[str] | None = None,
                  stopping=lambda: False) -> int | None:
    """Check the result, not the copy's exit code: rsync once more, as a dry run, and
    count the files it would still bring back (0 when everything's here);
    None when it can't say: stopped, out of time (D72.3), its answer not read
    in full, or rsync ended with an error (D72.4)."""
    check = [a for a in command(gate, bid, point, user, home, from_user, only, leave_out)
             if not a.startswith("--info=")]
    check[1:1] = ["-n", "--out-format=%i %n"]
    result = _dry_run(check, gate.rsync_env(), only, stopping)
    if result is None:
        return None
    output, code = result
    if code not in (0, 24):            # D72.4: a failed check isn't "nothing missing"
        log.get("restore").warning("the check after the copy ended with rsync exit %s", code)
        return None
    return sum(1 for row in output.decode("utf-8", "replace").splitlines() if row.startswith(">f"))


def bring_later_system(gate, bid: str, point: str, leave_out_system: list[str]) -> None:
    """What a Quick Rescue left in the system area (AI models and the like,
    restore/later.py), as root; a place the restore point doesn't have is
    fine (rsync 23). A file that's here is never touched."""
    from omabackups.restore import later
    wanted = [p for p in later.system_paths() if p not in leave_out_system]
    if not wanted:
        return
    root = Path(os.environ.get("OMABACKUPS_SYSROOT") or "/")
    done = subprocess.run(
        ["rsync", "-aHAX", "--ignore-existing", "--numeric-ids", "--files-from=-", "--from0", "-r",
         "-e", gate.rsh(), f"--rsync-path=fetch {bid} {point} system",
         f"{gate.rsync_target()}:system/", f"{root}/"],
        input=b"\0".join(p.lstrip("/").encode() for p in wanted) + b"\0",
        capture_output=True, env=gate.rsync_env())
    if done.returncode not in (0, 23, 24):
        raise OmaError("Your AI models and the like couldn't all be brought back.",
                       "Run Restore my files again: it carries on where it stopped.",
                       done.stderr.decode("utf-8", "replace").strip()[-2000:] or f"rsync exit {done.returncode}",
                       code="restore-failed")


def restore(point: str, user: str, home: Path | None = None, stopping=lambda: False,
            from_user: str = "", only: list[str] | None = None, leave_out: list[str] | None = None,
            leave_out_system: list[str] | None = None, total: int | None = None) -> dict:
    """Bring `user`'s home back from `point` (from `from_user`'s folder there,
    or just the paths in `only`). Returns the final state."""
    logger = log.get("restore")
    home = home or Path(pwd.getpwnam(user).pw_dir)
    state = {"point": point, "user": user, "percent": 0, "running": True, "since": int(time.time()),
             "step": "list"}           # D63: "Checking what's in the restore point..." from the start
    _say(state)
    server = location.load()
    gate, _away = location.connect(server)
    gate.check_version()
    bid = server["backup"]
    hold = gate.call("unlock", bid, data=keys.read_unlock_key())["hold"]
    keeper = run.HoldKeeper(gate, bid, hold, logger)
    try:
        from omabackups.restore import progress
        # D63, as a backup checks first: exactly what's still to come back.
        exact = to_bring(gate, bid, point, user, home, from_user, only, leave_out, stopping)
        if stopping():
            state.update(running=False, stopped=True)
            _say(state)
            return state
        watch = progress.Watch(state, exact if exact is not None else
                               progress.planned(_sizes(gate, bid, point), from_user or user, only, leave_out, total),
                               _say)
        _say(state)
        proc = subprocess.Popen(command(gate, bid, point, user, home, from_user, only, leave_out),
                                stdin=subprocess.PIPE if only is not None else subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=gate.rsync_env())
        _feed(proc, only)                  # D72.3: Stop is heard even while nothing comes through
        while not stopping():
            if not select.select([proc.stdout], [], [], 0.5)[0]:
                continue
            if not (chunk := os.read(proc.stdout.fileno(), 65536)):   # unbuffered: select sees it all
                break
            watch.feed(chunk)
        if stopping():
            _end(proc)
            state.update(running=False, stopped=True)
            _say(state)
            logger.info("restore my files from %s: stopped", point)
            return state
        error = proc.stderr.read().decode("utf-8", "replace")
        code = proc.wait()
        if code not in (0, 24):            # 24: some files vanished (fine)
            failure = OmaError("Your files couldn't all be brought back.",
                               "Run Restore my files again: it carries on where it stopped.",
                               error.strip()[-2000:] or f"rsync exit {code}", code="restore-failed")
            state.update(running=False, error=failure.as_dict())
        else:
            missing = still_missing(gate, bid, point, user, home, from_user, only, leave_out, stopping)
            if stopping():
                state.update(running=False, stopped=True)
            elif missing is None:
                failure = OmaError("Your files came back, but the check that everything's here didn't finish.",
                                   "Run Restore my files again: it checks again and brings back anything "
                                   "still missing.",
                                   "the check after the copy didn't finish cleanly (out of time, its answer not read, "
                                   "or rsync ended with an error: see the log)", code="restore-unchecked")
                state.update(running=False, error=failure.as_dict())
            elif missing:
                failure = OmaError(f"{missing} of your files didn't come back.",
                                   "Run Restore my files again: it brings back what's still missing.",
                                   f"a check after the copy found {missing} files still to bring back",
                                   code="restore-incomplete")
                state.update(running=False, error=failure.as_dict())
            else:
                from omabackups.core import partial      # the guard counts what's back (SPEC §9)
                from omabackups.restore import later
                if only is None:
                    bring_later_system(gate, bid, point, leave_out_system or [])
                state.update(running=False, done=True, percent=100)
                partial.note_restored(point, only, leave_out,
                                      later.brought(only, leave_out or [], leave_out_system or []))
                from omabackups.migrate import rename      # sync apps' folders (Migrate, 8b)
                if again := rename.later(user):
                    state["note"] = (f"{' and '.join(again)} now uses your folders here: "
                                     "start it again from the app menu.")
        _say(state)
        logger.info("restore my files from %s: %s", point,
                    "done" if state.get("done") else "stopped" if state.get("stopped") else "failed")
        return state
    finally:
        keeper.stop()
        try:
            gate.call("lock", bid, hold)
        except OmaError as exc:
            logger.warning("locking after restore: %s", exc.details)


def _sizes(gate, bid: str, point: str) -> dict | None:
    """The restore point's measured sizes (gate 18+); None when not there."""
    try:
        if gate.call("version").get("gate", 0) < 18:
            return None
        listed = gate.call("sizes", bid, point)
    except OmaError:
        return None
    return listed.get("parts") if listed.get("ready") else None


def serve(point: str, user: str) -> int:
    """Runs in omabackups-restore."""
    stop = {"now": False}
    signal.signal(signal.SIGTERM, lambda *_: stop.update(now=True))
    try:
        asked = json.loads(plan_file().read_text())
    except (OSError, ValueError):
        asked = {}
    if asked.get("point") != point:
        asked = {}
    try:
        state = restore(point, user, stopping=lambda: stop["now"],
                        from_user=asked.get("from_user") or "", only=asked.get("only"),
                        leave_out=clean_leave_out(asked.get("leave_out")),
                        leave_out_system=[p for p in asked.get("leave_out_system") or []
                                          if isinstance(p, str)],
                        total=asked.get("total") if isinstance(asked.get("total"), int) else None)
    except OmaError as exc:
        _say({"point": point, "user": user, "running": False, "error": exc.as_dict(),
              "since": int(time.time())})
        return 1
    return 0 if state.get("done") or state.get("stopped") else 1
