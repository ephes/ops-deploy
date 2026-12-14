"""Report whether the running Home Assistant process predates its installed packages.

Reads one JSON request from stdin: ``service`` (systemd unit name), ``virtualenv``
and optionally ``proc`` (the procfs root, for tests) and ``systemctl``. Prints
``{"success": true, "stale": bool}``. A unit without a main PID or a missing
virtualenv is not stale: there is no running process to replace.
"""

import glob
import json
import os
import subprocess
import sys


def main_pid(systemctl, service):
    out = subprocess.run(
        [systemctl, "show", "--property=MainPID", "--value", service],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    return int(out or "0")


def process_start(proc, pid):
    with open(os.path.join(proc, "stat")) as handle:
        boot = next(int(line.split()[1]) for line in handle if line.startswith("btime "))
    with open(os.path.join(proc, str(pid), "stat")) as handle:
        # Field 22 (starttime, in clock ticks after boot) follows the
        # parenthesised command name, which may itself contain spaces.
        fields = handle.read().rsplit(")", 1)[1].split()
    return boot + int(fields[19]) / os.sysconf("SC_CLK_TCK")


def newest_install(virtualenv):
    entries = glob.glob(os.path.join(virtualenv, "lib", "python*", "site-packages", "*.dist-info"))
    return max((os.stat(entry).st_mtime for entry in entries), default=None)


def main():
    request = json.loads(sys.stdin.readline())
    proc = request.get("proc", "/proc")
    pid = main_pid(request.get("systemctl", "systemctl"), request["service"])
    installed = newest_install(request["virtualenv"])
    stale = pid > 0 and installed is not None and process_start(proc, pid) < installed
    print(json.dumps({"success": True, "stale": stale}))


main()
