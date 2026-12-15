#!/usr/bin/env python3
"""End-to-end test of the worktree step on a throwaway repo. Run: python3 tests/test_worktrees.py
Builds a fake home with a bare 'remote', a main clone and one worktree per case, fake Claude app
records and transcripts, then checks preview changes nothing and apply removes exactly the right set."""
import datetime as dt
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

TOOL = Path(__file__).resolve().parent.parent / "bin/disk_cleanup.py"
PY = sys.executable  # /usr/bin/python3 is a stub that fails until the Xcode licence is accepted
OLD = time.time() - 5 * 86400


def sh(*a, cwd=None, check=True, env=None):
    r = subprocess.run(a, cwd=cwd, capture_output=True, text=True, env=env)
    if check and r.returncode:
        raise RuntimeError(f"{a}: {r.stderr}")
    return r.stdout.strip()


def git(*a, cwd):
    return sh("git", "-c", "user.email=t@t", "-c", "user.name=t", "-c", "commit.gpgsign=false", *a, cwd=cwd)


def make_old(wt: Path):
    gd = Path(git("rev-parse", "--absolute-git-dir", cwd=wt))
    for p in [gd / "logs/HEAD", gd / "HEAD", *wt.iterdir()]:
        if p.exists():
            os.utime(p, (OLD, OLD), follow_symlinks=False)


def main():
    tmp = Path(tempfile.mkdtemp(prefix="dc-test-")).resolve()
    home = tmp / "home"
    (home / ".config/disk-cleanup").mkdir(parents=True)
    remote = tmp / "remote.git"
    sh("git", "init", "-q", "--bare", "-b", "main", str(remote))
    repo = home / "code/repo"
    repo.parent.mkdir(parents=True)
    sh("git", "clone", "-q", str(remote), str(repo))
    (repo / "a.txt").write_text("a\n")
    (repo / ".gitignore").write_text(".env\nnode_modules/\ndata/\nbuild/\n*.log\n")
    git("add", ".", cwd=repo); git("commit", "-qm", "init", cwd=repo); git("push", "-q", "origin", "HEAD:main", cwd=repo)
    wts = repo / ".claude/worktrees"

    def add(name, branch=None, push=True, detach=False):
        p = wts / name
        if detach:
            git("worktree", "add", "-q", "--detach", str(p), "HEAD", cwd=repo)
        else:
            git("worktree", "add", "-q", "-b", branch or f"b/{name}", str(p), "HEAD", cwd=repo)
            if push:
                git("push", "-q", "origin", f"{branch or 'b/' + name}", cwd=p)
        return p

    expect = {}
    p = add("clean"); expect["clean"] = "remove"
    p = add("dirty"); (p / "a.txt").write_text("changed\n"); expect["dirty"] = "keep"
    p = add("untracked"); (p / "new.txt").write_text("x"); expect["untracked"] = "keep"
    p = add("unpushed"); (p / "b.txt").write_text("b"); git("add", ".", cwd=p); git("commit", "-qm", "local", cwd=p); expect["unpushed"] = "keep"
    p = add("detached", detach=True); expect["detached"] = "remove"
    p = add("merging"); expect["merging"] = "keep"
    p = add("recent"); expect["recent"] = "keep"
    p = add("workspace-1"); expect["workspace-1"] = "keep"          # protected by config glob
    p = add("live-lock"); expect["live-lock"] = "keep"
    p = add("stale-lock"); expect["stale-lock"] = "remove"
    p = add("chat-open"); expect["chat-open"] = "keep"
    p = add("chat-archived"); expect["chat-archived"] = "remove"
    p = add("cli-chat"); expect["cli-chat"] = "keep"                # only a terminal transcript names it
    p = add("in-use"); expect["in-use"] = "keep"
    p = add("dotenv"); (p / ".env").write_text("SECRET=1\n"); (p / "node_modules").mkdir(); (p / "node_modules/x.js").write_text("x" * 1000); expect["dotenv"] = "remove"
    p = add("ignored-build"); (p / "build").mkdir(); (p / "build/unique.db").write_text("valuable"); (p / "unique.log").write_text("diagnostic"); expect["ignored-build"] = "remove"
    p = add("nested-repo"); (p / "build/deeper").mkdir(parents=True); sh("git", "init", "-q", str(p / "build/deeper")); expect["nested-repo"] = "keep"
    p = add("bigdata"); (p / "data").mkdir(); (p / "data/db.bin").write_bytes(os.urandom(60 * 1024 * 1024)); expect["bigdata"] = "keep"
    p = add("skipwt"); git("update-index", "--skip-worktree", "a.txt", cwd=p); (p / "a.txt").write_text("hidden\n"); expect["skipwt"] = "keep"
    p = add("reflog")
    (p / "c.txt").write_text("c"); git("add", ".", cwd=p); git("commit", "-qm", "amended away", cwd=p)
    lost_sha = git("rev-parse", "HEAD", cwd=p); git("reset", "-q", "--hard", "HEAD~1", cwd=p); expect["reflog"] = "remove"
    p = add("sp ace é", branch="b/space"); expect["sp ace é"] = "remove"
    p = add("sym-1"); expect["sym-1"] = "keep"            # protected through a symlinked folder in the pattern
    p = add("badlog"); expect["badlog"] = "remove"        # history log names a commit git no longer has
    (p / "d.txt").write_text("d"); git("add", ".", cwd=p); git("commit", "-qm", "kept by history only", cwd=p)
    badlog_sha = git("rev-parse", "HEAD", cwd=p); git("reset", "-q", "--hard", "HEAD~1", cwd=p)
    # .gitmodules alone, never initialised: no submodule data, so it can go
    p = add("submod"); (p / ".gitmodules").write_text('[submodule "x"]\n\tpath = x\n\turl = ../x\n')
    git("add", ".gitmodules", cwd=p); git("commit", "-qm", "sub", cwd=p); git("push", "-q", "origin", "b/submod", cwd=p); expect["submod"] = "remove"
    # initialised submodule: its history lives in this worktree's git data
    p = add("submod-init"); (p / ".gitmodules").write_text('[submodule "x"]\n\tpath = x\n\turl = ../x\n')
    git("add", ".gitmodules", cwd=p); git("commit", "-qm", "sub", cwd=p); git("push", "-q", "origin", "b/submod-init", cwd=p)
    expect["submod-init"] = "keep"
    # a gitlink in the index but not in .gitmodules, with a whole repository checked out at it
    p = add("gitlink")
    head = git("rev-parse", "HEAD", cwd=p)
    sh("git", "clone", "-q", str(remote), str(p / "vend")); git("checkout", "-q", head, cwd=p / "vend")
    git("update-index", "--add", "--cacheinfo", f"160000,{head},vend", cwd=p); git("commit", "-qm", "gitlink", cwd=p)
    git("push", "-q", "origin", "b/gitlink", cwd=p); expect["gitlink"] = "keep"
    # reinstallable folders: pnpm's node_modules (marker present) is neither archived nor counted
    big = os.urandom(60 * 1024 * 1024)
    p = add("pnpm-modules"); (p / "node_modules/pkg").mkdir(parents=True); (p / "node_modules/.modules.yaml").write_text("x")
    (p / "node_modules/pkg/big.bin").write_bytes(big); (p / ".env").write_text("K=1\n"); expect["pnpm-modules"] = "remove"
    # ...but not while a pnpm patch is being edited inside it (that edit exists nowhere else)
    p = add("pnpm-patching"); (p / "node_modules/.pnpm_patches/pkg").mkdir(parents=True)
    (p / "node_modules/.modules.yaml").write_text("x"); (p / "node_modules/.pnpm_patches/pkg/big.bin").write_bytes(big)
    expect["pnpm-patching"] = "keep"
    # ...and never with a repository cloned somewhere inside it
    p = add("modules-repo"); (p / "node_modules/a/b").mkdir(parents=True); (p / "node_modules/.modules.yaml").write_text("x")
    sh("git", "init", "-q", str(p / "node_modules/a/b/debugging")); expect["modules-repo"] = "keep"
    # chats left open: unused for 20 days no longer protects; a seconds-not-ms timestamp counts as in use
    p = add("chat-idle"); expect["chat-idle"] = "remove"
    p = add("chat-bad-ts"); expect["chat-bad-ts"] = "keep"

    # worktrees outside .claude/worktrees: someone's own copy (kept) and one opted in via clean_also
    for name in ("mine", "scratch-1"):
        git("worktree", "add", "-q", "-b", f"b/{name}", str(repo.parent / name), "HEAD", cwd=repo)
        git("push", "-q", "origin", f"b/{name}", cwd=repo.parent / name)
        make_old(repo.parent / name)
    for name in expect:
        if name != "recent":
            make_old(wts / name)
    gd = lambda n: Path(git("rev-parse", "--absolute-git-dir", cwd=wts / n))
    (gd("merging") / "MERGE_HEAD").write_text(git("rev-parse", "HEAD", cwd=repo) + "\n")
    (gd("submod-init") / "modules/x").mkdir(parents=True); (gd("submod-init") / "modules/x/HEAD").write_text("ref\n")
    make_old(wts / "submod-init")
    gdb = gd("badlog")
    with open(gdb / "logs/HEAD", "a") as f:  # a commit missing from the object store
        f.write(f"{'1' * 40} {'2' * 40} t <t@t> 1700000000 +0000\treset: bogus\n")
    make_old(wts / "badlog")
    os.symlink(repo.parent, home / "link")
    # Claude stamps helper locks with the start time in UTC (not local time), so the check compares in UTC
    me = os.getpid()
    start = sh("ps", "-o", "lstart=", "-p", str(me), env={**os.environ, "TZ": "UTC", "LC_ALL": "C"})
    git("worktree", "lock", "--reason", f"claude agent agent-x (pid {me} start {start})", str(wts / "live-lock"), cwd=repo)
    git("worktree", "lock", "--reason", "claude agent agent-y (pid 99999 start Mon Jan  5 10:00:00 2026)", str(wts / "stale-lock"), cwd=repo)

    app = home / "Library/Application Support/Claude/claude-code-sessions/acct/org"
    app.mkdir(parents=True)
    def rec(sid, cwd, arch, **extra):
        f = app / f"local_{sid}.json"
        f.write_text(json.dumps({"sessionId": f"local_{sid}", "cliSessionId": sid, "cwd": str(cwd), "isArchived": arch, **extra}))
        return f
    rec("open1", wts / "chat-open", False)
    rec("arch1", wts / "chat-archived", True)
    rec("main1", repo, False)  # a chat working in the main clone must not protect its worktrees
    twenty_days = time.time() - 20 * 86400
    f = rec("idle1", wts / "chat-idle", False, lastActivityAt=int(twenty_days * 1000)); os.utime(f, (twenty_days, twenty_days))
    f = rec("badts1", wts / "chat-bad-ts", False, lastActivityAt=int(twenty_days)); os.utime(f, (twenty_days, twenty_days))
    proj = home / ".claude/projects/-code-repo"
    proj.mkdir(parents=True)
    (proj / "cli1.jsonl").write_text(json.dumps({"cwd": str(wts / "cli-chat"), "type": "user"}) + "\n")
    (proj / "arch1.jsonl").write_text(json.dumps({"cwd": str(wts / "chat-archived")}) + "\n")
    holder = subprocess.Popen(["sleep", "300"], cwd=wts / "in-use")

    (home / ".config/disk-cleanup/config.ini").write_text(
        f"[paths]\nprotect =\n    {wts}/workspace-*\n    {home}/link/repo/.claude/worktrees/sym-*\nclean_also =\n    {repo.parent}/scratch-*\n"
        f"repos =\n    {repo}\nrun_dirs =\n")
    env = {**os.environ, "DC_HOME": str(home), "DC_STEPS": "worktrees", "LC_ALL": "fr_FR.UTF-8", "LANG": "fr_FR.UTF-8"}

    def state():
        return sh("git", "worktree", "list", "--porcelain", cwd=repo) + "".join(
            sorted(str(x) for x in wts.glob("*/")))

    fails = []
    try:
        before = state()
        out = sh(PY, str(TOOL), env=env)
        if state() != before:
            fails.append("preview changed something")
        out = sh(PY, str(TOOL), "--apply", env=env)
        print(out)
        # worktrees kept for work that is on no remote are listed with sizes, and only those
        held = out.split("holding work that is on no remote", 1)[1].split("removed ", 1)[0] if "holding work that is on no remote" in out else ""
        for name in ("dirty", "untracked", "unpushed"):
            if f"/{name}  (" not in held:
                fails.append(f"{name}: not listed among the worktrees holding work that is on no remote")
        for name in ("clean", "workspace-1", "chat-open"):
            if f"/{name}  (" in held:
                fails.append(f"{name}: listed as holding work that is on no remote")
        for name, want in expect.items():
            got = "keep" if (wts / name).exists() else "remove"
            if got != want:
                fails.append(f"{name}: expected {want}, got {got}")
        if not (repo.parent / "mine").exists():
            fails.append("mine: a personal worktree was removed")
        if (repo.parent / "scratch-1").exists():
            fails.append("scratch-1: opted in via clean_also but kept")
        refs = sh("git", "for-each-ref", "--format=%(refname) %(objectname)", "refs/backup", cwd=repo)
        for name, want in expect.items():
            if want == "remove" and f"/{name.replace(' ', '_').replace('é', '_')}-" not in refs.replace(" ", " "):
                if not any(name.split()[0] in l for l in refs.splitlines()):
                    fails.append(f"{name}: no backup ref")
        if badlog_sha not in refs:
            fails.append("badlog: commit only its history had got no backup ref")
        if lost_sha not in refs:
            fails.append("reflog-only commit has no backup ref")
        tgzs = list((home / "Library/Application Support/DiskCleanup/backups").rglob("*.tgz"))
        dot = [t for t in tgzs if "dotenv" in t.name]
        if not dot or ".env" not in tarfile.open(dot[0]).getnames():
            fails.append(".env was not saved")
        elif not any("node_modules/x.js" == n for n in tarfile.open(dot[0]).getnames()):
            fails.append("ignored node_modules file was silently omitted from backup")
        build_backup = [t for t in tgzs if "ignored-build" in t.name]
        if not build_backup or not {"build/unique.db", "unique.log"} <= set(tarfile.open(build_backup[0]).getnames()):
            fails.append("unique ignored build/log content was not backed up")
        if not os.path.isdir(wts / "live-lock") or "locked" not in sh("git", "worktree", "list", "--porcelain", cwd=repo):
            fails.append("live lock was released")
        pn = [t for t in tgzs if "pnpm-modules" in t.name]
        names = set(tarfile.open(pn[0]).getnames()) if pn else set()
        if ".env" not in names:
            fails.append("pnpm-modules: .env was not saved")
        if any(n.startswith("node_modules") for n in names):
            fails.append("pnpm-modules: reinstallable node_modules was archived")

        # ---- scheduled runs: limits that a Clean up you start yourself does not have
        senv = {**env, "DC_STEPS": "worktrees,commands", "DC_ASSUME_AC": "1", "DC_NO_NOTIFY": "1"}
        marker = tmp / "hook-ran"
        cfg = home / ".config/disk-cleanup/config.ini"
        base_cfg = cfg.read_text() + f"[commands]\nafter_clean =\n    touch {marker}\n"
        cfg.write_text(base_cfg)
        sh(PY, str(TOOL), "--apply", env=senv)  # you confirm these rules (and your command runs)
        if not marker.exists():
            fails.append("a Clean up you started did not run your command")
        marker.unlink(missing_ok=True)

        def fresh(*names):
            for n in names:
                add(n); make_old(wts / n)

        fresh("sched-a", "sched-b")
        sh(PY, str(TOOL), "--apply", "--scheduled", env=senv)
        if (wts / "sched-a").exists() or (wts / "sched-b").exists():
            fails.append("scheduled run with confirmed rules did not remove eligible worktrees")
        if marker.exists():
            fails.append("scheduled run ran your commands without run_when_scheduled")
        fresh("sched-c", "sched-d")
        cfg.write_text(base_cfg.replace("[paths]", "[limits]\nscheduled_max_worktrees = 1\n\n[paths]"))
        out = sh(PY, str(TOOL), "--apply", "--scheduled", env=senv)
        if not ((wts / "sched-c").exists() and (wts / "sched-d").exists()) or "Run Clean up now once" not in out:
            fails.append("scheduled run removed worktrees under rules nobody confirmed")
        sh(PY, str(TOOL), "--apply", env=senv)  # confirm the new rules (removes c and d)
        fresh("sched-e", "sched-f")
        out = sh(PY, str(TOOL), "--apply", "--scheduled", env=senv)
        if not ((wts / "sched-e").exists() and (wts / "sched-f").exists()) or "more than scheduled_max_worktrees" not in out:
            fails.append("scheduled run went over scheduled_max_worktrees")

        # ---- alert: a scheduled run notifies when worktrees holding work on no remote pass the limit
        notes = tmp / "notifications.txt"
        aenv = {**senv, "DC_NOTIFY_LOG": str(notes)}
        seen = lambda: notes.read_text() if notes.exists() else ""
        cfg.write_text(cfg.read_text() + "\n[alerts]\nunpushed_work_gb = 0.000001\n")
        out = sh(PY, str(TOOL), "--apply", "--scheduled", env=aenv)
        if "ABOVE your" not in out or "work that is not on the server" not in seen():
            fails.append("scheduled run did not alert on worktrees holding unpushed work past the limit")
        notes.unlink(missing_ok=True)
        out = sh(PY, str(TOOL), "--apply", env=aenv)
        if "work that is not on the server" in seen() or "ABOVE your" not in out:
            fails.append("a Clean up you started should show the alert in its report, without a notification")
        notes.unlink(missing_ok=True)
        cfg.write_text(cfg.read_text().replace("unpushed_work_gb = 0.000001", "unpushed_work_gb = 0"))
        out = sh(PY, str(TOOL), "--apply", "--scheduled", env=aenv)
        if "work that is not on the server" in seen() or "ABOVE your" in out:
            fails.append("the alert fired although unpushed_work_gb = 0 turns it off")
        notes.unlink(missing_ok=True)
        cfg.write_text(cfg.read_text().replace("unpushed_work_gb = 0", "unpushed_work_gb = 100000"))
        out = sh(PY, str(TOOL), "--apply", "--scheduled", env=aenv)
        if "work that is not on the server" in seen() or "holding work that is on no remote" not in out or "ABOVE your" in out:
            fails.append("under the limit: the alert fired, or the report did not list the held worktrees")
    finally:
        holder.kill()
    print("\nFAILED:\n  " + "\n  ".join(fails) if fails else f"\nall {len(expect)} cases passed ({tmp})")
    if not fails:
        shutil.rmtree(tmp)
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
