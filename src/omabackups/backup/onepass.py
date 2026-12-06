"""Anything but a small change: one regular rsync pass (D71).

A normal day's change is small, and only those files go, by the list the
laptop's own snapshots give in seconds. Anything else (a big change like
an Omarchy update, a backup that didn't finish, a skip-list change) goes as
one regular rsync pass of that part from its snapshot: it sends what's
different, deletes what's gone and skips what's identical, and a pass that
was cut off simply carries on at the next one. (6 Dec 2026: lists of
546,000 changes after Omarchy 4.6 hit every limit; rsync comparing the
whole laptop with the server took about 2 minutes when measured.)
"""

from dataclasses import dataclass

BIG = 50_000            # changed files, deletes and moves in one part


@dataclass
class OnePass:
    total: int = 0          # about how much it sends (0: not known)
    why: str = ""           # for the log and "how" it went


def big(plan) -> bool:
    return len(plan.files) + len(plan.ranges) + len(plan.ops) > BIG
