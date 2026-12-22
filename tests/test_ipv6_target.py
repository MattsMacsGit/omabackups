"""D73: a long (IPv6) server address works for sending. SSH takes a bare
IPv6 address, rsync's user@host:path doesn't (it cut the address at its first
colon: "Could not resolve hostname fd00"), so rsync's target puts it in
brackets. Checked with a real rsync, not only the string."""

import subprocess
import sys

from omabackups.where.server import Gate as Server

V6 = "fd00:192:0:2::34"                  # a made-up home (ULA) address


def test_an_ipv6_address_goes_in_brackets_for_rsync():
    assert Server(V6).rsync_target() == f"omabackups-gate@[{V6}]"
    assert Server("fe80::1%wlan0").rsync_target() == "omabackups-gate@[fe80::1%wlan0]"


def test_ipv4_addresses_and_names_are_unchanged():
    assert Server("192.0.2.34").rsync_target() == "omabackups-gate@192.0.2.34"
    assert Server("server.local").rsync_target() == "omabackups-gate@server.local"


def test_a_real_rsync_reaches_the_whole_ipv6_address(tmp_path):
    # rsync runs its remote shell as: <rsh> [-l user] host rsync --server ...
    # This one notes the host, then runs that rsync here, so a real copy happens.
    seen = tmp_path / "host"
    rsh = tmp_path / "rsh"
    rsh.write_text(f"""#!{sys.executable}
import os, sys
args = sys.argv[1:]
if args[:1] == ["-l"]:
    args = args[2:]
open({str(seen)!r}, "w").write(args[0])
os.execvp(args[1], args[1:])
""")
    rsh.chmod(0o755)
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.txt").write_text("hello")
    dest = tmp_path / "dest"
    dest.mkdir()
    done = subprocess.run(["rsync", "-a", "-e", str(rsh), f"{tmp_path / 'src'}/",
                           f"{Server(V6).rsync_target()}:{dest}/"], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    assert seen.read_text() == V6
    assert (dest / "a.txt").read_text() == "hello"
