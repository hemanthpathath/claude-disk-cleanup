#!/usr/bin/env python3
"""Test of the build-cache step on a throwaway home folder. Run: python3 tests/test_caches.py
Checks: a cache a running program uses is skipped in preview and apply alike; caches under the
cache_wipe_min_gb limit are kept; bigger ones are wiped; Go cache entries are removed only if still
unused right before deletion. Real caches are never touched (only DC_HOME and a fake GOCACHE)."""
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

TOOL = Path(__file__).resolve().parent.parent / "bin/disk_cleanup.py"
PY = "/usr/bin/python3" if os.path.exists("/usr/bin/python3") else sys.executable
MB = 1024 * 1024


def fill(d: Path, mb: int):
    d.mkdir(parents=True, exist_ok=True)
    (d / "blob").write_bytes(os.urandom(mb * MB))


def main():
    fails = []
    tmp = Path(tempfile.mkdtemp(prefix="dc-cache-test-")).resolve()
    home = tmp / "home"
    (home / ".config/disk-cleanup").mkdir(parents=True)
    (home / ".config/disk-cleanup/config.ini").write_text("[limits]\ncache_wipe_min_gb = 0.02\n")  # about 20 MB
    pip = home / "Library/Caches/pip"
    yarn = home / "Library/Caches/Yarn"
    npm = home / ".npm/_cacache"
    fill(pip, 30)    # over the limit: wiped
    fill(yarn, 12)   # over the 10 MB floor, under the limit: kept
    fill(npm, 30)    # over the limit but a program is using it: kept
    holder = subprocess.Popen(["sleep", "300"], cwd=npm)

    # unit check: an entry used after the scan survives; a still-old one goes
    spec = importlib.util.spec_from_file_location("dc", TOOL)
    dc = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(dc)
    old, used = tmp / "old-entry", tmp / "used-entry"
    for f in (old, used):
        f.write_bytes(b"x" * 100)
        os.utime(f, (time.time() - 7 * 3600,) * 2)
    os.utime(used, None)  # a build touched it after the scan
    if dc.remove_if_still_old(str(used), 6 * 60) is not None or not used.exists():
        fails.append("Go: an entry used since the scan was deleted")
    if dc.remove_if_still_old(str(old), 6 * 60) != 100 or old.exists():
        fails.append("Go: a still-unused entry was not deleted")

    env = {**os.environ, "DC_HOME": str(home), "DC_STEPS": "caches"}
    gocache = None
    if shutil.which("go"):
        gocache = tmp / "gocache"
        (gocache / "ab").mkdir(parents=True)
        (gocache / "README").write_text("go cache\n")
        for name, age_h in (("old-a", 10), ("fresh-b", 1)):
            f = gocache / "ab" / name
            f.write_bytes(b"y" * 1000)
            os.utime(f, (time.time() - age_h * 3600,) * 2)
        env["GOCACHE"] = str(gocache)
    try:
        prev = subprocess.run([PY, str(TOOL)], env=env, capture_output=True, text=True).stdout
        print(prev)
        if "npm download cache: in use" not in prev:
            fails.append("preview did not report the in-use npm cache as skipped")
        if "Yarn cache" not in prev or "kept (wiped only above" not in prev:
            fails.append("preview did not report the small Yarn cache as kept")
        if not (pip.exists() and yarn.exists() and npm.exists()):
            fails.append("preview changed something")
        out = subprocess.run([PY, str(TOOL), "--apply"], env=env, capture_output=True, text=True).stdout
        print(out)
        if pip.exists():
            fails.append("pip cache over the limit was not wiped")
        if not (yarn / "blob").exists():
            fails.append("Yarn cache under the limit was wiped")
        if not (npm / "blob").exists():
            fails.append("npm cache in use by a program was wiped")
        if gocache:
            if (gocache / "ab/old-a").exists():
                fails.append("Go: old entry was not removed")
            if not (gocache / "ab/fresh-b").exists() or not (gocache / "README").exists():
                fails.append("Go: a recent entry or the README was removed")
        else:
            print("(go not installed: end-to-end Go check skipped)")
    finally:
        holder.kill()
    if fails:
        print("\nFAILED:\n  " + "\n  ".join(fails) + f"\n(files kept for a look: {tmp})")
    else:
        shutil.rmtree(tmp, ignore_errors=True)
        print("\nall cache checks passed")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
