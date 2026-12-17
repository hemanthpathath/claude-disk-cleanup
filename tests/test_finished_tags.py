#!/usr/bin/env python3
"""End-to-end test of finished-chat tags on a throwaway repo. Run: python3 tests/test_finished_tags.py

A chat that ran its end-of-work clean-up leaves a tag for its folder (~/.claude/finished-chats). This checks
what a tag may speed up (no idle wait, squash-landed work recognised, an open chat record no longer
protecting, reinstallable folders trimmed from tagged folders that stay) and every way a tag must be ignored."""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

TOOL = Path(__file__).resolve().parent.parent / "bin/disk_cleanup.py"
PY = sys.executable
HOUR = 3600


def sh(*a, cwd=None, check=True, env=None):
    r = subprocess.run(a, cwd=cwd, capture_output=True, text=True, env=env)
    if check and r.returncode:
        raise RuntimeError(f"{a}: {r.stderr}")
    return r.stdout.strip()


def git(*a, cwd):
    return sh("git", "-c", "user.email=t@t", "-c", "user.name=t", "-c", "commit.gpgsign=false", *a, cwd=cwd)


def aged(wt: Path, seconds: float):
    """Make the folder look last used this long ago (what the app's idle rule reads)."""
    when = time.time() - seconds
    gd = Path(git("rev-parse", "--absolute-git-dir", cwd=wt))
    for p in [gd / "logs/HEAD", gd / "HEAD", *wt.iterdir()]:
        if p.exists():
            os.utime(p, (when, when), follow_symlinks=False)


def main():
    tmp = Path(tempfile.mkdtemp(prefix="dc-tags-")).resolve()
    home = tmp / "home"
    (home / ".config/disk-cleanup").mkdir(parents=True)
    tags = home / ".claude/finished-chats"
    tags.mkdir(parents=True)
    remote = tmp / "remote.git"
    sh("git", "init", "-q", "--bare", "-b", "main", str(remote))
    repo = home / "code/repo"
    repo.parent.mkdir(parents=True)
    sh("git", "clone", "-q", str(remote), str(repo))
    (repo / "a.txt").write_text("a\n")
    (repo / ".gitignore").write_text(".env\nnode_modules/\n.next/\n")
    git("add", ".", cwd=repo); git("commit", "-qm", "init", cwd=repo); git("push", "-q", "origin", "HEAD:main", cwd=repo)
    wts = repo / ".claude/worktrees"

    def add(name, push=True):
        p = wts / name
        git("worktree", "add", "-q", "-b", f"b/{name}", str(p), "origin/main", cwd=repo)
        if push:
            git("push", "-q", "origin", f"b/{name}", cwd=p)
        return p

    def local_commit(p, name, text):
        (p / name).write_text(text); git("add", ".", cwd=p); git("commit", "-qm", name, cwd=p)

    def tag(p, work="pushed", allow=("trim", "remove"), ago=HOUR, **over):
        status = subprocess.run(["git", "status", "--porcelain", "--untracked-files=all"], cwd=p, capture_output=True, text=True).stdout
        body = {"version": 1, "by": "finish-chat", "folder": str(p.resolve()), "branch": git("symbolic-ref", "--short", "HEAD", cwd=p),
                "head": git("rev-parse", "HEAD", cwd=p), "status": hashlib.sha256(status.encode()).hexdigest(),
                "tagged_at": time.time() - ago, "work": work, "blocked_by": [], "allow": list(allow), **over}
        f = tags / (hashlib.sha256(str(p.resolve()).encode()).hexdigest()[:16] + ".json")
        f.write_text(json.dumps(body))
        return f

    def modules(p, nested_repo=False):
        (p / "node_modules/pkg").mkdir(parents=True); (p / "node_modules/.modules.yaml").write_text("x")
        (p / "node_modules/pkg/big.bin").write_bytes(os.urandom(300 * 1024))
        (p / "web/.next/cache").mkdir(parents=True); (p / "web/.next/cache/x").write_text("built")
        if nested_repo:
            sh("git", "init", "-q", str(p / "node_modules/pkg/debugging"))

    expect, trimmed, tagfiles = {}, {}, {}
    # --- what a tag may speed up (every folder below was last used 2 hours ago; the idle rule wants 24)
    p = add("tag-pushed"); tagfiles["tag-pushed"] = tag(p); expect["tag-pushed"] = "remove"
    p = add("untagged-recent"); expect["untagged-recent"] = "keep"
    # two folders whose commits exist only locally, then the same content lands on main as one squash commit
    p = add("tag-landed", push=False); local_commit(p, "l.txt", "landed content\n")
    tag(p, work="landed"); expect["tag-landed"] = "remove"
    landed_sha = git("rev-parse", "HEAD", cwd=p)
    p = add("untagged-landed", push=False); local_commit(p, "l.txt", "landed content\n"); expect["untagged-landed"] = "keep"
    (repo / "l.txt").write_text("landed content\n"); git("add", ".", cwd=repo); git("commit", "-qm", "squash of tag-landed", cwd=repo)
    git("push", "-q", "origin", "HEAD:main", cwd=repo)
    p = add("tag-chat-open"); tag(p); expect["tag-chat-open"] = "remove"        # its open chat has been silent since the tag
    p = add("tag-chat-active"); tag(p); expect["tag-chat-active"] = "keep"      # its open chat was used after the tag
    p = add("tag-chat-unknown"); tag(p); expect["tag-chat-unknown"] = "keep"    # an open chat with no known last use
    # --- a tag that claims more than is true, or no longer fits, changes nothing
    p = add("tag-not-landed", push=False); local_commit(p, "n.txt", "never landed\n"); tag(p, work="landed"); expect["tag-not-landed"] = "keep"
    p = add("tag-stale-head"); tag(p); local_commit(p, "later.txt", "x\n"); git("push", "-q", "origin", "b/tag-stale-head", cwd=p)
    expect["tag-stale-head"] = "keep"
    p = add("tag-stale-branch"); tag(p); git("branch", "-m", "b/renamed", cwd=p); git("push", "-q", "origin", "b/renamed", cwd=p)
    expect["tag-stale-branch"] = "keep"
    p = add("tag-touched"); tag(p); expect["tag-touched"] = "keep"          # used 30 minutes ago, after the tag
    p = add("tag-fresh"); modules(p); tag(p, ago=120); expect["tag-fresh"] = "keep"; trimmed["tag-fresh"] = False  # tagged 2 minutes ago
    # edited deep in the tree after the tag: no time the idle rule reads moves, git's account of the folder does
    p = add("tag-status-changed"); (p / "deep/x").mkdir(parents=True); (p / "deep/x/seed.txt").write_text("s\n")
    git("add", ".", cwd=p); git("commit", "-qm", "seed", cwd=p); git("push", "-q", "origin", "b/tag-status-changed", cwd=p)
    modules(p); tag(p); expect["tag-status-changed"] = "keep"; trimmed["tag-status-changed"] = False
    p = add("tag-wrong-folder"); tag(p, folder=str(tmp / "elsewhere")); expect["tag-wrong-folder"] = "keep"
    p = add("tag-garbled"); tag(p).write_text("{not json"); expect["tag-garbled"] = "keep"
    p = add("tag-trim-only"); tag(p, allow=("trim",)); expect["tag-trim-only"] = "keep"   # clean, but removal not allowed
    # --- trimming: tagged folders that stay give back what can be reinstalled; nothing else does
    p = add("tag-dirty"); (p / "unsaved.txt").write_text("work in progress\n"); (p / ".env").write_text("K=1\n"); modules(p)
    tagfiles["tag-dirty"] = tag(p, work="only_here", allow=("trim",), blocked_by=["1 new file(s) are in no commit"])
    expect["tag-dirty"] = "keep"; trimmed["tag-dirty"] = True
    p = add("untagged-modules"); modules(p); expect["untagged-modules"] = "keep"; trimmed["untagged-modules"] = False
    p = add("tag-in-use"); modules(p); tag(p); expect["tag-in-use"] = "keep"; trimmed["tag-in-use"] = False
    p = add("tag-nested-repo"); (p / "unsaved.txt").write_text("x\n"); modules(p, nested_repo=True); tag(p, allow=("trim",))
    expect["tag-nested-repo"] = "keep"; trimmed["tag-nested-repo"] = False
    git("fetch", "-q", "origin", cwd=repo)

    for name in expect:
        aged(wts / name, 2 * HOUR)
    aged(wts / "untagged-landed", 5 * 86400)
    os.utime(wts / "tag-touched" / "a.txt", (time.time() - 1800, time.time() - 1800))
    deep = wts / "tag-status-changed/deep/x"
    keep = deep.stat()
    (deep / "later.txt").write_text("written after the tag\n")
    os.utime(deep, (keep.st_atime, keep.st_mtime))
    orphan = tags / ("0" * 16 + ".json")
    orphan.write_text(json.dumps({"version": 1, "folder": str(wts / "gone-already"), "allow": ["remove"], "tagged_at": time.time() - HOUR}))

    app = home / "Library/Application Support/Claude/claude-code-sessions/acct/org"
    app.mkdir(parents=True)
    def rec(sid, cwd, last_use=None):
        f = app / f"local_{sid}.json"
        body = {"sessionId": f"local_{sid}", "cliSessionId": sid, "cwd": str(cwd), "isArchived": False}
        if last_use is not None:
            body["lastActivityAt"] = int(last_use * 1000)
        f.write_text(json.dumps(body))
        if last_use is not None:
            os.utime(f, (last_use, last_use))
    rec("open1", wts / "tag-chat-open", time.time() - 2 * HOUR)       # silent since before the tag (1 hour ago)
    rec("active1", wts / "tag-chat-active", time.time() - 600)        # used 10 minutes ago, after the tag
    rec("unknown1", wts / "tag-chat-unknown")                         # no last use recorded: counts as in use
    (app / "local_main1.json").write_text(json.dumps({"sessionId": "local_main1", "cliSessionId": "main1", "cwd": str(repo), "isArchived": False}))
    holder = subprocess.Popen(["sleep", "300"], cwd=wts / "tag-in-use")
    marker_clean, marker_sched = tmp / "ran-after-clean", tmp / "ran-after-scheduled"
    (home / ".config/disk-cleanup/config.ini").write_text(
        f"[paths]\nrepos =\n    {repo}\nrun_dirs =\n[commands]\nafter_clean =\n    touch {marker_clean}\nafter_scheduled =\n    touch {marker_sched}\n")
    env = {**os.environ, "DC_HOME": str(home), "DC_STEPS": "worktrees,commands", "DC_ASSUME_AC": "1", "DC_NO_NOTIFY": "1"}

    def state():
        listing = sorted(str(x.relative_to(home)) for x in home.rglob("*") if ".git/" not in str(x) and "Library" not in str(x))
        return sh("git", "worktree", "list", "--porcelain", cwd=repo) + "\n".join(listing)

    fails = []
    try:
        before = state()
        out = sh(PY, str(TOOL), env=env)
        if state() != before:
            fails.append("preview changed something")
        for needle in ("finished chats (tagged by the finish-chat clean-up)", "to trim in them: 2 reinstallable folders in 1 worktrees"):
            if needle not in out:
                fails.append(f"preview does not say: {needle}")
        # a scheduled run before you confirmed the rules: removes and trims nothing, runs only after_scheduled
        out = sh(PY, str(TOOL), "--apply", "--scheduled", env=env)
        if "Run Clean up now once" not in out or not (wts / "tag-pushed").exists() or not (wts / "tag-dirty/node_modules").exists():
            fails.append("scheduled run acted on tags under rules nobody confirmed")
        if not marker_sched.exists() or marker_clean.exists():
            fails.append(f"scheduled run: after_scheduled ran={marker_sched.exists()}, after_clean ran={marker_clean.exists()} (want yes, no)")
        marker_sched.unlink(missing_ok=True)
        out = sh(PY, str(TOOL), "--apply", env=env)
        print(out)
        if not marker_clean.exists() or marker_sched.exists():
            fails.append("a Clean up you started must run after_clean and not after_scheduled")
        for name, want in expect.items():
            got = "keep" if (wts / name).exists() else "remove"
            if got != want:
                fails.append(f"{name}: expected {want}, got {got}")
        for name, want in trimmed.items():
            gone = not (wts / name / "node_modules").exists() and not (wts / name / "web/.next").exists()
            if gone != want:
                fails.append(f"{name}: reinstallable folders {'removed' if gone else 'kept'}, expected {'removed' if want else 'kept'}")
        d = wts / "tag-dirty"
        if not ((d / "unsaved.txt").read_text() == "work in progress\n" and (d / ".env").read_text() == "K=1\n" and (d / "web").is_dir()):
            fails.append("tag-dirty: trimming touched something other than the reinstallable folders")
        if "trimmed_at" not in json.loads(tagfiles["tag-dirty"].read_text()):
            fails.append("tag-dirty: the trim was not noted in its tag")
        if tagfiles["tag-pushed"].exists():
            fails.append("tag-pushed: its tag outlived the folder")
        if orphan.exists():
            fails.append("a tag whose folder was already gone was not dropped")
        refs = sh("git", "for-each-ref", "--format=%(refname) %(objectname)", "refs/backup", cwd=repo)
        if landed_sha not in refs:
            fails.append("tag-landed: no backup ref for its commit")
        if git("rev-parse", "-q", "--verify", "refs/heads/b/tag-landed", cwd=repo) != landed_sha:
            fails.append("tag-landed: its branch did not survive")
        # the trimmed folder's tag still fits, so a second run does not treat it as used since
        out = sh(PY, str(TOOL), env=env)
        if "tag ignored" in out and "tag-dirty" in out.split("tag ignored", 1)[1].splitlines()[0]:
            fails.append("tag-dirty: its tag stopped fitting after the trim")
        # ignoring tags altogether: nothing tagged goes early
        p = add("tag-off"); tag(p); aged(p, 2 * HOUR)
        cfg = home / ".config/disk-cleanup/config.ini"
        cfg.write_text(cfg.read_text() + "[limits]\nfinished_grace_minutes = 0\n")
        sh(PY, str(TOOL), "--apply", env=env)
        if not (wts / "tag-off").exists():
            fails.append("tag-off: removed although finished_grace_minutes = 0 turns tags off")
    finally:
        holder.kill()
        shutil.rmtree(tmp, ignore_errors=True)
    if fails:
        print("\nFAILED:\n  " + "\n  ".join(fails))
        return 1
    print(f"\nall {len(expect) + 1} tag cases passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
