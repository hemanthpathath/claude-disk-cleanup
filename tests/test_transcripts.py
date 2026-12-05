#!/usr/bin/env python3
"""Test of the remembered transcript scan. Run: python3 tests/test_transcripts.py
A transcript is read in full once; later runs read only lines added since. The remembered folders
must always equal (or, for a half-written line, exceed) what a full read finds."""
import importlib.util
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

TOOL = Path(__file__).resolve().parent.parent / "bin/disk_cleanup.py"


def line(cwd, pad=0):
    return (json.dumps({"type": "user", "cwd": cwd, "text": "x" * pad}) + "\n").encode()


def main():
    tmp = Path(tempfile.mkdtemp(prefix="dc-tx-test-")).resolve()
    os.environ["DC_HOME"] = str(tmp)
    spec = importlib.util.spec_from_file_location("dc", TOOL)
    dc = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(dc)
    fails = []

    def scan(t, cached):
        return dc.tx_folders(t, t.stat(), cached)

    def full(t):
        return set(dc.tx_cwds(t.read_bytes()))

    def check(label, entry, t, want):
        got = set(entry[5])
        if got != want:
            fails.append(f"{label}: got {sorted(got)}, want {sorted(want)}")
        if not full(t) <= got:
            fails.append(f"{label}: remembers less than a full read")

    t = tmp / "chat.jsonl"
    t.write_bytes(line("/a", 5000) + line("/b"))
    e = scan(t, None); check("first read", e, t, {"/a", "/b"})
    if scan(t, e) is not e:
        fails.append("unchanged file was read again")
    with open(t, "ab") as f:
        f.write(line("/c"))
    e = scan(t, e); check("appended line", e, t, {"/a", "/b", "/c"})
    with open(t, "ab") as f:
        f.write(line("/half")[:-1])  # written without its newline yet
    e = scan(t, e); check("half-written line", e, t, {"/a", "/b", "/c", "/half"})
    with open(t, "ab") as f:
        f.write(b"\n" + line("/d"))
    e = scan(t, e); check("line completed + more", e, t, {"/a", "/b", "/c", "/half", "/d"})
    with open(t, "r+b") as f:  # rewritten in place, same file, different and longer content
        f.write(line("/z", 9000)); f.truncate()
    e = scan(t, e); check("rewritten in place", e, t, {"/z"})
    t2 = tmp / "new.jsonl"; t2.write_bytes(line("/y")); os.replace(t2, t)  # replaced by a new file
    e = scan(t, e); check("replaced file", e, t, {"/y"})
    e = scan(t, ["garbage"]); check("corrupt remembered entry", e, t, {"/y"})

    # whole remembered-results file corrupt: ignored, then rewritten
    (tmp / "Library/Application Support/DiskCleanup").mkdir(parents=True, exist_ok=True)
    (dc.STATE / "transcript-folders.json").write_text("{not json")
    if dc.load_tx_cache() != {}:
        fails.append("a corrupt results file was not ignored")
    dc.save_tx_cache({"x": [1]})
    if dc.load_tx_cache() != {"x": [1]}:
        fails.append("results file was not saved")

    if fails:
        print("FAILED:\n  " + "\n  ".join(fails) + f"\n(files kept: {tmp})")
        return 1
    shutil.rmtree(tmp, ignore_errors=True)
    print("all transcript checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
