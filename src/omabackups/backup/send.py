"""Moving one part's files to the backup server (D25).

full():     rsync of the whole part (an old gatekeeper, a boot partition, a
            check of every file's contents): rsync checks every file.
check():    D49 C: a dry run that lists what a full backup would send, with
            sizes, and what it would delete (backup/todo.py keeps the list).
copy():     sends exactly such a list, rsync's log ticking each item off.
everyday(): the improved mix: replay renames/deletes, send changed ranges of
            big files, rsync only the changed files.
copy() and everyday() report an honest bar (backup/meter.py) and stop when
nothing has moved for 3 minutes.
"""

import json
import os
import re
import struct
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from omabackups.backup import batches, todo
from omabackups.backup.changes import Plan
from omabackups.backup.meter import Meter
from omabackups.backup.skips import Skips
from omabackups.core import log
from omabackups.core.errors import OmaError
from omabackups.where.server import Gate

BASE = ["-aHAX", "--numeric-ids", "--partial-dir=.rsync-partial"]
_RANGE = struct.Struct(">QQ")
# rsync --info=progress2: "  1,234,567  12%   1.23MB/s ...": bytes so far. Only
# that shape: with -ii a line per file goes by too, and a name has digits.
_PROGRESS = re.compile(rb"([\d,]+)B?\s+\d+%\s+[\d.,]+[kKMGT]?B/s")
LIVE = ["--info=progress2"]
REPORT_EVERY = 2


STATS = {"files_checked": "Number of files", "files_sent": "Number of regular files transferred",
         "file_bytes": "Total transferred file size", "wire_bytes": "Total bytes sent"}


class Sender:
    def __init__(self, gate: Gate, backup: str, line: str, compress: bool = False,
                 report=lambda fields: None, stuck_todo: str = "", itemize: bool = False):
        self.gate, self.backup, self.line = gate, backup, line
        self.stats = {}     # per part: what rsync really sent
        self.compress = compress   # D25: zstd only when away
        self.report = report       # report(fields): the bar's numbers, every few seconds
        self.stuck_todo = stuck_todo or "The next backup carries on from where this one got to."
        self.itemize = itemize     # gatekeeper 21+: a full backup logs every file it checks

    def _command(self, part: str, source: str, extra: list[str]) -> list[str]:
        return ["rsync", *BASE, "--stats", *(["-z", "--zc=zstd"] if self.compress else []), *extra,
                "-e", self.gate.rsh(),
                f"--rsync-path=send {self.backup} {self.line} {part}",
                f"{source.rstrip('/')}/", f"{self.gate.rsync_target()}:{part}/"]

    def _rsync(self, part: str, source: str, extra: list[str], meter: Meter | None = None,
               base: int = 0, ticks: Path | None = None) -> bytes:
        """One rsync run. With a meter: the honest bar (bytes so far on top of
        `base`), and a stop when nothing has moved for 3 minutes. Returns its
        output, raw (file names needn't be UTF-8)."""
        command = self._command(part, source, [*extra, *(LIVE if meter else [])])
        log.get("send").debug("rsync %s %s", part, " ".join(extra))
        started = time.monotonic()
        if meter is None:
            done = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  env=self.gate.rsync_env())
            code, out, err, stuck = done.returncode, done.stdout, done.stderr, False
        else:
            code, out, err, stuck = self._live(command, meter, base, ticks)
        text = out.decode("utf-8", "replace")
        # What rsync really did, so a slow backup explains itself.
        found = {key: int(m.group(1).replace(",", "")) for key, label in STATS.items()
                 if (m := re.search(rf"^{label}: ([\d,]+)", text, re.M))}
        found["seconds"] = round(time.monotonic() - started, 1)
        if "-n" not in extra:
            self.stats[part] = {k: self.stats.get(part, {}).get(k, 0) + v for k, v in found.items()}
        log.get("send").info("%s: %s files %s (%s bytes of file data, %s bytes on the wire) "
                             "out of %s checked, in %s s", part, found.get("files_sent", "?"),
                             "to send" if "-n" in extra else "sent",
                             found.get("file_bytes", "?"), found.get("wire_bytes", "?"),
                             found.get("files_checked", "?"), found["seconds"])
        if stuck:
            raise OmaError("Your backup stopped: nothing moved for 3 minutes.", self.stuck_todo,
                           f"{part}: no data sent and no file finished for 3 minutes "
                           f"({meter.sent} of {meter.total} bytes this time)", code="send-stuck")
        if b"No space left on device" in err:          # D50
            from omabackups.backup.check import WONT_FIT_TODO
            raise OmaError(f"Your backup ran out of room while sending {part}: "
                           "this won't fit on your backup location.", WONT_FIT_TODO,
                           err.decode("utf-8", "replace").strip()[-2000:], code="backup-full")
        # 24: some files vanished while being sent (normal for a live /boot).
        if code not in (0, 24):
            what, todo = stopped_because(code, err)
            raise OmaError(what, todo, f"{part}: rsync exit {code}: "
                           + (err.decode("utf-8", "replace").strip()[-2000:] or "no message"), code="send-failed")
        return out

    def _live(self, command: list[str], meter: Meter, base: int, ticks: Path | None):
        """rsync with its progress read as it goes; stopped if stuck."""
        with tempfile.TemporaryFile() as err:
            proc = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=err, env=self.gate.rsync_env())
            seen, tail = {"sent": 0}, bytearray()

            def read():
                window = b""
                while chunk := proc.stdout.read1(1 << 16):
                    tail.extend(chunk)
                    del tail[:-65536]                     # the stats come at the end
                    window = (window + chunk)[-4096:]
                    if found := _PROGRESS.findall(window):
                        seen["sent"] = int(found[-1].replace(b",", b""))
            reader = threading.Thread(target=read, daemon=True)
            reader.start()
            stuck, reported = False, 0.0
            while proc.poll() is None:
                time.sleep(0.5)
                grown = ticks.stat().st_size if ticks and ticks.exists() else None
                meter.update(sent=base + seen["sent"], ticks=grown)
                if time.monotonic() - reported >= REPORT_EVERY:
                    self.report(meter.snapshot())
                    reported = time.monotonic()
                if meter.stuck():
                    stuck = True
                    proc.terminate()
                    try:
                        proc.wait(timeout=20)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                    break
            reader.join(timeout=20)
            code = proc.wait()
            meter.update(sent=base + seen["sent"])
            err.seek(0)
            return code, bytes(tail), err.read(), stuck

    def check(self, part: str, source: str, skips: Skips) -> tuple[list, list, int]:
        """D49 C: what a full backup of `source` would send and delete, and the
        part's whole size. Once."""
        from omabackups.backup.full import total_size
        out = self._rsync(part, source, ["-n", "-8", f"--out-format={todo.OUT_FORMAT}",
                                         "--delete", "--delete-excluded", *skips.rsync_rules()])
        items, deletes = todo.parse_check(out)
        return items, deletes, total_size(out)

    def remove(self, part: str, ops: list) -> None:
        """Deletes (and renames) on the server, in order, in parts it always
        accepts (backup/batches.py)."""
        for some in batches.parts(ops):
            self.gate.call("apply", self.backup, self.line, part, data=json.dumps(some).encode())

    def copy(self, part: str, source: str, items: list[tuple[str, int]], already: int = 0) -> None:
        """Exactly the to-do list, each item ticked off in todo's log as it goes."""
        meter = Meter(sum(size for _, size in items), already)
        self.report(meter.snapshot())
        if not items:
            return
        log_file = todo.folder(part) / "done.log"
        with tempfile.NamedTemporaryFile("wb", prefix="omabackups-todo-") as listing:
            listing.write(b"\0".join(p.encode("utf-8", "surrogateescape") for p, _ in items) + b"\0")
            listing.flush()
            named = ["-ii", f"--log-file-format={todo.LOG_FORMAT_ALL}"] if self.itemize else \
                [f"--log-file-format={todo.LOG_FORMAT}"]
            self._rsync(part, source, [f"--files-from={listing.name}", "--from0",
                                       f"--log-file={log_file}", *named], meter, ticks=log_file)
        meter.update(sent=meter.total)
        self.report({**meter.snapshot(), "percent": 100})

    def onepass(self, part: str, source: str, skips: Skips, total: int = 0, estimate=None) -> None:
        """Anything but a small change (D71): the part in one regular rsync
        pass from its snapshot, deletes included, with the bar. Every item it
        sends or deletes goes in its log, so the stuck stop sees deleting and
        checking as movement too. `estimate`: the total, worked out while
        this already sends (the bar shows "so far" until then)."""
        meter = Meter(total)
        self.report(meter.snapshot())
        if estimate and not total:
            def work_out():
                try:
                    meter.total = max(meter.total, int(estimate()))
                except Exception as exc:  # noqa: BLE001  (the bar just stays "so far")
                    log.get("send").warning("%s: no total for the bar: %s", part, exc)
            threading.Thread(target=work_out, daemon=True).start()
        todo.folder(part).mkdir(parents=True, exist_ok=True)
        log_file = todo.folder(part) / "pass.log"
        log_file.unlink(missing_ok=True)
        self._rsync(part, source, ["--delete", "--delete-excluded", f"--log-file={log_file}",
                                   "--log-file-format=%i %n", *skips.rsync_rules()],
                    meter, ticks=log_file)
        log_file.unlink(missing_ok=True)
        meter.update(sent=meter.total)
        self.report({**meter.snapshot(), "percent": 100})

    def resend(self, part: str, source: str, paths: list[str]) -> None:
        """Damaged files again, by name, whole (-I: even though size and date
        still match; -W: no deltas against the damaged copy). Audit 4.2."""
        with tempfile.NamedTemporaryFile("wb", prefix="omabackups-damaged-") as listing:
            listing.write(b"\0".join(p.encode("utf-8", "surrogateescape") for p in paths) + b"\0")
            listing.flush()
            self._rsync(part, source, [f"--files-from={listing.name}", "--from0", "-I", "-W"])

    def full(self, part: str, source: str, skips: Skips, checksum: bool = False) -> None:
        """checksum: compare every file's contents, not just size and date
        (after the health check found damaged files: they're sent again)."""
        self._rsync(part, source, ["--delete", "--delete-excluded", *(["-c"] if checksum else []),
                                   *skips.rsync_rules()])

    def everyday(self, part: str, snapshot: str, plan: Plan, total: int = 0) -> None:
        meter = Meter(total)
        self.report(meter.snapshot())
        if plan.ops:
            self.remove(part, plan.ops)      # in parts: one big update's list was over the limit
        for path, spans in plan.ranges.items():
            self._ranges(part, snapshot, path, spans, meter)
        if plan.files:
            with tempfile.NamedTemporaryFile("wb", prefix="omabackups-files-") as listing:
                listing.write(b"\0".join(p.encode("utf-8", "surrogateescape") for p in plan.files) + b"\0")
                listing.flush()
                self._rsync(part, snapshot, [f"--files-from={listing.name}", "--from0"], meter, base=meter.sent)
        meter.update(sent=meter.total)
        self.report({**meter.snapshot(), "percent": 100})

    def _ranges(self, part: str, snapshot: str, path: str, spans: list, meter: Meter | None = None) -> None:
        full = Path(snapshot) / path
        info = full.stat()
        head = {"path": path, "size": info.st_size, "mode": info.st_mode, "uid": info.st_uid,
                "gid": info.st_gid, "mtime_ns": info.st_mtime_ns}

        def feed(pipe):
            pipe.write(json.dumps(head).encode() + b"\n")
            with open(full, "rb") as f:
                for offset, length in spans:
                    length = max(0, min(length, info.st_size - offset))
                    pipe.write(_RANGE.pack(offset, length))
                    f.seek(offset)
                    while length:
                        chunk = f.read(min(length, 1 << 20))
                        if not chunk:
                            raise OmaError(f"{path} got shorter while it was being sent.",
                                           "The next backup sends it again.", code="send-failed")
                        pipe.write(chunk)
                        length -= len(chunk)
                        if meter:
                            meter.update(sent=meter.sent + len(chunk))

        self.gate.call_streaming("ranges", self.backup, self.line, part, feed=feed)


def stopped_because(code: int, err: bytes = b"") -> tuple[str, str]:
    """A copy that stopped, in plain words (1.x rsync_failure_text; wording
    agreed 14 Nov). One that never got a byte from the server didn't lose a
    connection: it never had one (D73)."""
    if code == 11:
        return ("Your backup stopped responding partway through.",
                "Check its power and cable, then press Resume backup.")
    if code in (10, 12, 30, 35, 255):
        from omabackups.where import location
        try:
            disk = location.load().get("kind") == "disk"
        except OmaError:
            disk = False
        if disk:
            return ("Your backup disk stopped responding partway through.",
                    "Check it's still plugged in, then press Resume backup.")
        if b"(0 bytes received so far)" in err:
            return ("Couldn't connect to your backup server.",
                    "Check it's switched on and connected, then press Resume backup.")
        return ("Lost the connection to your backup server partway through.",
                "Check it's switched on and connected, then press Resume backup.")
    if code == 20:
        return "The copy was interrupted.", "Press Resume backup to carry on."
    return "Copying stopped with an error.", "Press Resume backup to try again."

