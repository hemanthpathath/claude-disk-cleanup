#!/usr/bin/env python3
"""Schedule options on a throwaway home: --schedule HH:MM writes the LaunchAgent, --schedule-status reads it,
bad times are refused, --schedule off removes it. launchctl is replaced by a stub that records its calls.
Run: python3 tests/test_schedule.py"""
import os
import plistlib
import subprocess
import sys
import tempfile
from pathlib import Path

TOOL = Path(__file__).resolve().parent.parent / "bin/disk_cleanup.py"
PY = sys.executable  # /usr/bin/python3 is a stub that fails until the Xcode licence is accepted


def main():
    tmp = Path(tempfile.mkdtemp(prefix="dc-sched-")).resolve()
    calls = tmp / "launchctl-calls"
    stub = tmp / "launchctl"
    stub.write_text(f'#!/bin/sh\necho "$@" >> "{calls}"\n')
    stub.chmod(0o755)
    env = dict(os.environ, DC_HOME=str(tmp), DC_CONFIG=str(tmp / "config.ini"), DC_STATE=str(tmp / "state"),
               DC_LOGS=str(tmp / "logs"), DC_LAUNCH_AGENTS=str(tmp / "agents"), DC_LAUNCHCTL=str(stub))

    def dc(*args):
        return subprocess.run([PY, str(TOOL), *args], env=env, capture_output=True, text=True)

    fails = []

    def check(cond, what):
        print(("ok   " if cond else "FAIL ") + what)
        if not cond:
            fails.append(what)

    check(dc("--schedule-status").stdout.strip() == "off", "status is off before any schedule")
    r = dc("--schedule", "11:00")
    plist = tmp / "agents/local.disk-cleanup.scheduled.plist"
    check(r.returncode == 0 and plist.exists(), "--schedule 11:00 writes the LaunchAgent")
    d = plistlib.loads(plist.read_bytes())
    check(d["StartCalendarInterval"] == {"Hour": 11, "Minute": 0}, "runs daily at 11:00")
    check(d["ProgramArguments"][-2:] == ["--apply", "--scheduled"], "runs a normal apply marked scheduled")
    check("--idle-caches" not in d["ProgramArguments"], "never the recent-cache mode")
    check("python" in os.path.basename(d["ProgramArguments"][0]) and "caffeinate" not in d["ProgramArguments"][0],
          "launchd runs Python itself, so a stop signal reaches its handler")
    check(d.get("ExitTimeOut", 0) >= 300, "a stop gives a running worktree removal time to finish")
    check(not d["ProgramArguments"][0].startswith("/usr/bin/python3") or not os.path.exists("/opt/homebrew/bin/python3"),
          "prefers a real Python over Apple's /usr/bin/python3 stub")
    check(dc("--schedule-status").stdout.strip() == "daily at 11:00", "status reads it back")
    log = calls.read_text()
    check("bootstrap" in log and str(plist) in log, "loads it with launchctl bootstrap")

    r = dc("--schedule", "7:5")
    check(r.returncode == 2, "refuses a malformed time")
    check(dc("--schedule-status").stdout.strip() == "daily at 11:00", "a refused time keeps the old schedule")
    check(dc("--schedule", "24:00").returncode == 2, "refuses 24:00")

    check(dc("--schedule", "07:30").returncode == 0 and dc("--schedule-status").stdout.strip() == "daily at 07:30",
          "changing the time replaces the schedule")
    r = dc("--schedule", "off")
    check(r.returncode == 0 and not plist.exists(), "--schedule off removes it")
    check(dc("--schedule-status").stdout.strip() == "off", "status is off again")
    check(dc("--apply", "--scheduled", "--idle-caches", "--builds-paused").returncode == 2,
          "--scheduled refuses the recent-cache mode")
    check(dc("--scheduled").returncode == 2, "--scheduled refuses a preview")

    print(f"\n{len(fails)} failures" if fails else "\nall schedule checks passed")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
