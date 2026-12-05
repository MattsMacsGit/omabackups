"""Lists for the backup server, sent in parts it always accepts.

The gatekeeper reads at most 16 MB of a list in one call (8 MB for a
restore point's notes). After a big system update (6 Dec 2026: 558
packages, 267,013 new system files) the reuse list came to ~27 MB, was
cut off, and the server said "the list to reuse is damaged": no backup
until it was split. Every list goes in parts of at most LIMIT bytes.
"""

import json

LIMIT = 4 << 20


def parts(items: list, limit: int = LIMIT):
    """Consecutive runs of items whose JSON stays under limit (order kept)."""
    run, size = [], 2
    for item in items:
        cost = len(json.dumps(item).encode()) + 2      # and the ", " between items
        if run and size + cost > limit:
            yield run
            run, size = [], 2
        run.append(item)
        size += cost
    if run:
        yield run
