"""Finding the backup server, by name or address, at home or away (D17, D48).

What was typed at setup can be an address, the server's name, name.local or
its Tailscale name. Every time the server is reached it says where it is
(the gatekeeper's `addresses`), and those are remembered (1.x: a new address
from the router never sends backups down the tunnel). The candidates:

  1. its home addresses (learnt), and what was typed if it isn't Tailscale
  2. name.local (mDNS), if a bare name was typed
  3. its Tailscale name and addresses: away

All are tried at once (D69): a home one that answers wins, Tailscale only
when none of them did (in turn, 3 s each, it took ~27 s away from home).

Only a Tailscale route counts as away (the size limit, D17). The server's
host key is checked the same way at every address (ssh.py's HostKeyAlias).
The Rescue USB carries the same list and tries the same order (no limit).
"""

import ipaddress
import json
import os
import queue
import socket
import threading
import time

from omabackups.core import log, paths
from omabackups.core.errors import OmaError
from omabackups.core.state import write_atomic

HOME_WAIT = 3     # seconds to wait for a home address
AWAY_WAIT = 8
TAILNET = (ipaddress.ip_network("100.64.0.0/10"), ipaddress.ip_network("fd7a:115c:a1e0::/48"))


def answers(address: str, wait: float) -> bool:
    if os.environ.get("OMABACKUPS_SYSROOT"):      # tests: no network
        return address in os.environ.get("OMABACKUPS_TEST_REACHABLE", "test").split(",")
    try:
        with socket.create_connection((address, 22), timeout=wait):
            return True
    except OSError:
        return False


def _ip(address: str):
    try:
        return ipaddress.ip_address(address.split("%")[0])
    except ValueError:
        return None


def tailscale(address: str) -> bool:
    """Reached through Tailscale: its addresses, a *.ts.net name, or a name
    Tailscale's DNS answers with one of its addresses (a bare name often is:
    MagicDNS's search domain)."""
    ip = _ip(address)
    if ip is not None:
        return any(ip in net for net in TAILNET)
    if address.rstrip(".").endswith(".ts.net"):
        return True
    if os.environ.get("OMABACKUPS_SYSROOT"):      # tests: no name lookups
        return False
    try:
        found = {_ip(i[4][0]) for i in socket.getaddrinfo(address, 22, proto=socket.IPPROTO_TCP)}
    except OSError:
        return False
    return bool(found) and all(f is not None and any(f in net for net in TAILNET) for f in found)


def _bare_name(address: str) -> bool:
    return _ip(address) is None and "." not in address.rstrip(".")


def local_addresses() -> set[str]:
    """This computer's own addresses. A server address that is also one of
    these is never tried: it would reach this computer itself (a server's
    Docker or VM addresses, 172.17.0.1 or 10.0.2.15, exist here too)."""
    if os.environ.get("OMABACKUPS_SYSROOT"):      # tests: no network
        return set(filter(None, os.environ.get("OMABACKUPS_TEST_LOCAL", "").split(",")))
    import subprocess
    try:
        done = subprocess.run(["ip", "-j", "addr", "show"], capture_output=True, text=True, timeout=5)
        return {a["local"] for i in json.loads(done.stdout or "[]") for a in i.get("addr_info", [])}
    except (OSError, ValueError, subprocess.SubprocessError):
        return set()


def candidates(server: dict) -> list[tuple[str, bool]]:
    """(address, away?) in the order to try them; never one of this
    computer's own."""
    typed = server["address"]
    typed_away = tailscale(typed)
    home = list(server.get("home", [])) + ([] if typed_away else [typed])
    if _bare_name(typed):
        home.append(f"{typed}.local")
    away = list(server.get("away", [])) + ([typed] if typed_away else [])
    out, seen = [], set(local_addresses())
    for address, is_away in [(a, False) for a in home] + [(a, True) for a in away]:
        if address and address not in seen:
            seen.add(address)
            out.append((address, is_away))
    return out


def route(server: dict) -> tuple[str, bool]:
    """(the address to use, away?)."""
    tried = candidates(server)
    found = first_to_answer(tried)
    if found:
        if found[1]:
            log.get("network").info("away from home: using %s", found[0])
        return found
    raise OmaError("Your backup can't be reached.",
                   "Check the network (and Tailscale, if you're away from home). The next "
                   "backup tries again by itself.",
                   "tried " + (", ".join(a for a, _ in tried) or "no address"), code="unreachable")


def learn_addresses(gate, server: dict) -> None:
    """Whenever the server is reached: remember where it is now, at home and
    on Tailscale (D48)."""
    try:
        if gate.call("version").get("gate", 0) < 3:
            return
        found = gate.call("addresses")
    except OmaError:
        return
    home, away = split(found)
    changed = False
    for key, value in (("home", home), ("away", away)):
        if value and value != server.get(key):
            server[key] = value
            changed = True
    if changed:
        write_atomic(paths.server_file(), (json.dumps(server, indent=2) + "\n").encode(), 0o644)


learn_away_addresses = learn_addresses      # the name before D48


def first_to_answer(tried: list[tuple[str, bool]]) -> tuple[str, bool] | None:
    """All at once (D69): the first home address to answer; else, once no
    home one can any more, the first answering away one in order."""
    results: queue.Queue = queue.Queue()
    for n, (address, away) in enumerate(tried):
        threading.Thread(target=lambda n=n, a=address, w=AWAY_WAIT if away else HOME_WAIT:
                         results.put((n, answers(a, w))), daemon=True).start()
    homes = {n for n, (_, away) in enumerate(tried) if not away}
    start = time.monotonic()
    answered, deadline = [], start + AWAY_WAIT + 2      # a name lookup can hang past its wait
    for _ in tried:
        # Once Tailscale answered, a home address gets its wait and a moment more, not longer.
        until = min(deadline, start + HOME_WAIT + 1) if answered else deadline
        try:
            n, ok = results.get(timeout=max(0.0, until - time.monotonic()))
        except queue.Empty:          # nothing more in time: Tailscale if it answered, else nothing
            break
        homes.discard(n)
        if ok and not tried[n][1]:
            return tried[n]
        if ok:
            answered.append(n)
        if answered and not homes:
            return tried[min(answered)]
    return tried[min(answered)] if answered else None


def split(found: dict) -> tuple[list[str], list[str]]:
    """The gatekeeper's answer as (home addresses, IPv4 first; away: Tailscale name and addresses)."""
    home = []
    for a in found.get("addresses", []):
        ip = _ip(a)
        if ip is None or ip.is_loopback or ip.is_link_local or any(ip in net for net in TAILNET):
            continue
        home.append(str(ip))
    home.sort(key=lambda a: (_ip(a).version, a))
    ts = found.get("tailscale") or {}
    away = [a for a in [ts.get("name", ""), *ts.get("ips", [])] if a and _usable(a)]
    return home, away


def _usable(address: str) -> bool:
    ip = _ip(address)
    if ip is not None:
        return not (ip.is_loopback or ip.is_link_local)
    return all(part.replace("-", "").isalnum() for part in address.rstrip(".").split("."))
