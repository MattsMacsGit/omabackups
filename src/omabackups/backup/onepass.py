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

from collections.abc import Callable
from dataclasses import dataclass, field

BIG = 50_000            # changed files, deletes and moves in one part
UNFINISHED = "the last backup didn't finish"


@dataclass
class OnePass:
    total: int = 0          # about how much it sends (0: not known yet)
    why: str = ""           # for the log and "how" it went
    # Worked out while the pass already sends (a backup that didn't finish):
    # the bar gets its total a minute in, and nothing waits for it.
    estimate: Callable | None = field(default=None, repr=False, compare=False)


def big(plan) -> bool:
    return len(plan.files) + len(plan.ranges) + len(plan.ops) > BIG
