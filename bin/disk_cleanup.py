#!/usr/bin/env python3
"""disk-cleanup: frees disk space that building and testing with Claude leaves behind.

Preview by default (changes nothing). `--apply` carries it out.

    disk-cleanup                preview
    disk-cleanup --apply        do it
    disk-cleanup --init-config  write the default config file and print its path

What it removes, and the rule that keeps each step from losing work, is in README.md.
Settings: ~/.config/disk-cleanup/config.ini (written on first run).
"""
from __future__ import annotations

import configparser
import datetime as dt
import fcntl
import fnmatch
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import hashlib
import time
import unicodedata
from pathlib import Path

HOME = Path(os.environ.get("DC_HOME", str(Path.home())))
CONFIG = Path(os.environ.get("DC_CONFIG", str(HOME / ".config/disk-cleanup/config.ini")))
STATE = Path(os.environ.get("DC_STATE", str(HOME / "Library/Application Support/DiskCleanup")))
LOGS = Path(os.environ.get("DC_LOGS", str(HOME / "Library/Logs/DiskCleanup")))
CLAUDE_APP = Path(os.environ.get("DC_CLAUDE_APP", str(HOME / "Library/Application Support/Claude/claude-code-sessions")))
CLAUDE_PROJECTS = Path(os.environ.get("DC_CLAUDE_PROJECTS", str(HOME / ".claude/projects")))
os.environ["GIT_OPTIONAL_LOCKS"] = "0"  # git status must not take index.lock under a running agent
os.environ["PATH"] = os.pathsep.join([str(HOME / ".local/bin"), "/opt/homebrew/bin", "/usr/local/bin",
                                      "/usr/bin", "/bin", "/usr/sbin", "/sbin", os.environ.get("PATH", "")])

DEFAULT_CONFIG = """\
# disk-cleanup settings. Paths may use ~ and * ? [] globs. One path per line under a key.

[limits]
# A worktree a Claude chat used as its folder is protected while the chat is open in the app.
# For chats the app does not know (terminal claude), a transcript touched this recently protects it.
chat_days = 14
# A worktree must have had no git activity and no top-level change for this long.
idle_hours = 24
# Go build cache entries unused this long are removed (Go refreshes used entries hourly).
go_idle_hours = 6
# Agent run workspaces and Xcode build products older than this are removed.
run_days = 14
# The golangci-lint, npm, pip and Yarn caches are wiped whole only when bigger than this, so builds
# do not start cold every time for little space.
cache_wipe_min_gb = 5
# Ignored files (like .env) larger than this in total keep a worktree, rather than being lost.
ignored_backup_mb = 50

[paths]
# Worktrees that are never removed: your own long-lived working copies.
#   e.g.  ~/code/myrepo/workspace-*
protect =
# Worktrees not made by Claude that may also be cleaned (Claude-made ones are judged anyway:
# under a .claude/worktrees folder, holding a Claude helper lock, or recorded by the Claude app).
#   e.g.  ~/code/myrepo/scratch-*
clean_also =
# Nothing under these is ever removed.
never =
# Extra repositories to look in, besides the ones Claude chats work in.
repos =
# Big folders to list at the end of the report for you to decide on (never removed).
report =
# Agent run folders: <dir>/<run>/workspace is removed when old and finished.
#   e.g.  ~/.local/share/my-agent/runs
run_dirs =

[commands]
# Shell commands run right after the worktree step (before Docker), one per line, from your home folder.
# Use them for tools that clean up after themselves (dev databases, Docker stacks of a dev tool).
# after_clean runs on Clean up; after_preview on Preview, so give a dry-run form there.
#   e.g.  after_clean   = cd ~/code/myrepo && mytool gc --yes
#         after_preview = cd ~/code/myrepo && mytool gc --dry-run
after_clean =
after_preview =
"""

HEAVY_IGNORED = {
    "node_modules", ".next", "dist", "build", "out", "target", ".turbo", ".cache", "coverage", ".venv", "venv",
    "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".gradle", "DerivedData", ".parcel-cache",
    ".svelte-kit", ".nuxt", ".expo", ".dart_tool", "Pods", ".pnpm-store", "test-results", "playwright-report",
    ".vercel", ".output", "storybook-static", ".eslintcache", ".tsbuildinfo", "bin", "obj",
}
APP_WORKTREES: set[str] = set()
STOP = [False]
CRITICAL = [False]


def on_term(*_):
    STOP[0] = True
    if not CRITICAL[0]:
        raise SystemExit(130)


LOCK_RE = re.compile(r"^claude agent .*\(pid (\d+) start (.+)\)\s*$")
IN_PROGRESS = ["MERGE_HEAD", "rebase-merge", "rebase-apply", "CHERRY_PICK_HEAD", "REVERT_HEAD", "BISECT_LOG"]


# ----------------------------------------------------------------------------- helpers
class Ctx:
    def __init__(self, apply: bool):
        self.apply = apply
        self.cfg = load_config()
        self.today = dt.date.today().isoformat()
        self.removed_k = 0


def load_config() -> configparser.ConfigParser:
    if not CONFIG.exists():
        CONFIG.parent.mkdir(parents=True, exist_ok=True)
        CONFIG.write_text(DEFAULT_CONFIG)
    c = configparser.ConfigParser(interpolation=None)
    c.read_string(DEFAULT_CONFIG)
    c.read(CONFIG)
    return c


def cfg_int(ctx: Ctx, key: str) -> int:
    return ctx.cfg.getint("limits", key)


def cfg_float(ctx: Ctx, key: str) -> float:
    return ctx.cfg.getfloat("limits", key)


def cfg_paths(ctx: Ctx, key: str) -> list[str]:
    raw = ctx.cfg.get("paths", key, fallback="")
    return [os.path.expanduser(l.strip()) for l in raw.splitlines() if l.strip() and not l.strip().startswith("#")]


def real(p) -> str:
    return os.path.realpath(os.path.expanduser(str(p)))


def norm(p: str) -> str:
    """Key for comparing paths: symlinks resolved, Unicode NFC, case folded."""
    return unicodedata.normalize("NFC", real(p)).casefold()


def under(path: str, roots) -> bool:
    n = norm(path)
    return any(n == norm(r) or n.startswith(norm(r).rstrip("/") + "/") for r in roots)


def inside(child: str, parent_norm: str) -> bool:
    """child (already normalised) is parent or below it."""
    return child == parent_norm or child.startswith(parent_norm + "/")


def glob_key(g: str) -> str:
    """Pattern with its fixed leading folders resolved like norm(), so symlinked folders still match."""
    g = os.path.expanduser(g)
    parts = g.split("/")
    i = next((k for k, x in enumerate(parts) if any(ch in x for ch in "*?[")), len(parts))
    fixed, rest = "/".join(parts[:i]) or "/", "/".join(parts[i:])
    base = real(fixed)
    return unicodedata.normalize("NFC", base + ("/" + rest if rest else "")).casefold()


def matches(path: str, globs) -> bool:
    n = norm(path)
    return any(fnmatch.fnmatchcase(n, glob_key(g)) for g in globs)


def run(cmd, cwd=None, timeout=600, check=False, env=None) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout, check=check,
                              stdin=subprocess.DEVNULL, env=env)
    except FileNotFoundError:
        return subprocess.CompletedProcess(cmd, 127, "", f"{cmd[0]}: not found")
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(cmd, 124, "", f"{cmd[0]}: timed out")


def git(*args, cwd=None) -> subprocess.CompletedProcess:
    return run(["git", *args], cwd=cwd)


def have(tool: str) -> bool:
    return shutil.which(tool) is not None


def du_k(*paths) -> int:
    ps = [str(p) for p in paths if os.path.exists(p)]
    if not ps:
        return 0
    r = run(["du", "-sk", *ps], timeout=1800)
    return sum(int(l.split("\t")[0]) for l in r.stdout.splitlines() if l.split("\t")[0].isdigit())


def gb(k: int) -> str:
    return f"{k / 1048576:.1f} GB"


def free_k() -> int:
    st = os.statvfs(str(HOME))
    return st.f_bavail * st.f_frsize // 1024


def step(title: str):
    print(f"\n== {title}", flush=True)


def say(msg: str):
    print(f"   {msg}", flush=True)


def tilde(p: str) -> str:
    h = str(HOME)
    return "~" + p[len(h):] if p == h or p.startswith(h + "/") else p


# ----------------------------------------------------------------------------- caches
def go_cache_scan(root: Path, minutes: int) -> tuple[list[tuple[str, int]], int]:
    """One walk of the Go build cache: entries unused for `minutes` (path, bytes), and the whole
    cache's disk use in KB (counted as du does), so the cache is not walked a second time."""
    cutoff = time.time() - minutes * 60
    old, used = [], 0
    for dirpath, _, files in os.walk(root):
        for f in files:
            p = os.path.join(dirpath, f)
            try:
                st = os.lstat(p)
            except OSError:
                continue
            used += st.st_blocks * 512
            if dirpath != str(root) and st.st_mtime < cutoff:  # README/trim.txt sit at the top
                old.append((p, st.st_size))
    return old, used // 1024


def remove_if_still_old(p: str, minutes: int) -> int | None:
    """Delete a cache file only if it is still unused for `minutes` right now (Go touches entries
    it uses), so a build that picked it up after the scan keeps it. Returns bytes freed, None if kept."""
    try:
        st = os.lstat(p)
        if st.st_mtime >= time.time() - minutes * 60:
            return None
        os.remove(p)
        return st.st_size
    except OSError:
        return None


def step_caches(ctx: Ctx):
    step(f"Build caches")
    never = [real(p) for p in cfg_paths(ctx, "never")]
    # Go: only entries unused for go_idle_hours, so builds running now keep what they use
    gocache = run(["go", "env", "GOCACHE"]).stdout.strip() if have("go") else ""
    if gocache and (Path(gocache) / "README").exists() and not under(real(gocache), never):
        mins = cfg_int(ctx, "go_idle_hours") * 60
        old, total_k = go_cache_scan(Path(gocache), mins)
        k = sum(s for _, s in old) // 1024
        say(f"Go build cache: {gb(k)} unused for {mins // 60}h+, of {gb(total_k)}")
        if ctx.apply:
            freed = skipped = 0
            for p, _ in old:
                n = remove_if_still_old(p, mins)
                if n is None:
                    skipped += 1
                else:
                    freed += n
            if skipped:
                say(f"  {skipped} entries were used by a build since the scan and were kept")
            ctx.removed_k += freed // 1024
    simple = [
        ("golangci-lint cache", HOME / "Library/Caches/golangci-lint"),
        ("npm download cache", HOME / ".npm/_cacache"),
        ("pip cache", HOME / "Library/Caches/pip"),
        ("Yarn cache", HOME / "Library/Caches/Yarn"),
    ]
    try:
        busy = in_use_paths()  # in preview too, so preview promises only what apply will do
    except RuntimeError as ex:
        say(f"{ex}; the caches below are left alone")
        simple = []
    min_gb = cfg_float(ctx, "cache_wipe_min_gb")
    for name, p in simple:
        if not p.exists() or under(real(p), never):
            continue
        if any(inside(b, norm(str(p))) for b in busy):
            say(f"{name}: in use by a running program, skipped")
            continue
        k = du_k(p)
        if k < 10240:
            continue
        if k < min_gb * 1024 * 1024:
            say(f"{name}: {gb(k)}, kept (wiped only above {min_gb:g} GB, cache_wipe_min_gb in settings)")
            continue
        say(f"{name}: {gb(k)}")
        if ctx.apply:
            if name.startswith("golangci") and have("golangci-lint"):
                run(["golangci-lint", "cache", "clean"])
            else:
                shutil.rmtree(p, ignore_errors=True)
            ctx.removed_k += k


def step_xcode_brew(ctx: Ctx):
    step("Xcode build products, unavailable simulators, Homebrew downloads")
    never = [real(p) for p in cfg_paths(ctx, "never")]
    dd = HOME / "Library/Developer/Xcode/DerivedData"
    if dd.exists() and not under(real(dd), never):
        cutoff = time.time() - cfg_int(ctx, "run_days") * 86400
        old = [p for p in dd.iterdir() if p.is_dir() and p.stat().st_mtime < cutoff]
        if old:
            k = du_k(*old)
            say(f"Xcode build products untouched {cfg_int(ctx, 'run_days')} days: {len(old)} projects, {gb(k)}")
            if ctx.apply:
                for p in old:
                    shutil.rmtree(p, ignore_errors=True)
                ctx.removed_k += k
    if ctx.apply and have("xcrun"):
        run(["xcrun", "simctl", "delete", "unavailable"])
    if have("brew"):
        bc = run(["brew", "--cache"], timeout=60).stdout.strip()
        if bc and os.path.isdir(bc) and not under(real(bc), never):
            cutoff = time.time() - cfg_int(ctx, "run_days") * 86400
            old = [p for p, _ in ((q, 0) for q in Path(bc).rglob("*")) if p.is_file() and not p.is_symlink()
                   and p.stat().st_mtime < cutoff]
            k = sum(p.stat().st_size for p in old) // 1024
            if k > 10240:
                say(f"Homebrew downloads older than {cfg_int(ctx, 'run_days')} days: {gb(k)}")
                if ctx.apply:
                    for p in old:
                        try:
                            p.unlink()
                        except OSError:
                            pass
                    ctx.removed_k += k


# ----------------------------------------------------------------------------- chats
TX_CWD_RE = re.compile(rb'"cwd"\s*:\s*"((?:[^"\\]|\\.)*)"')
TX_CACHE_VERSION = 2


REAL_ONCE: dict[str, str] = {}


def real_once(p: str) -> str:
    """real() remembered for this run: transcripts repeat the same folders, and resolving some is slow
    (on macOS every lookup under /home goes through the automounter)."""
    if p not in REAL_ONCE:
        REAL_ONCE[p] = real(p)
    return REAL_ONCE[p]


def tx_cwds(data: bytes) -> set[str]:
    out = set()
    for m in set(TX_CWD_RE.findall(data)):
        try:
            v = json.loads(b'"' + m + b'"')
        except Exception:
            continue
        if isinstance(v, str) and v.startswith("/"):
            out.add(v)
    return out


def load_tx_cache() -> dict:
    try:
        d = json.loads((STATE / "transcript-folders.json").read_text())
        return d["files"] if d.get("version") == TX_CACHE_VERSION else {}
    except Exception:
        return {}


def save_tx_cache(files: dict):
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        tmp = STATE / "transcript-folders.json.tmp"
        tmp.write_text(json.dumps({"version": TX_CACHE_VERSION, "files": files}))
        os.replace(tmp, STATE / "transcript-folders.json")
    except OSError:
        pass  # only a speed-up; the next run reads in full


def tail_hash(f, upto: int) -> str:
    """Hash of the 4 KB before `upto`: if they still match, the file only grew after them."""
    f.seek(max(0, upto - 4096))
    return hashlib.sha1(f.read(upto - max(0, upto - 4096))).hexdigest()


def tx_folders(t: Path, st, cached) -> list:
    """Folders (cwd) one transcript names, as [inode, mtime_ns, size, read_up_to, tail_hash, folders].
    Transcripts only grow, so a run reads only the lines added since the last one. The file is read in
    full again if it was replaced, shrank, or the bytes before the last read point changed."""
    key = [st.st_ino, st.st_mtime_ns, st.st_size]
    ok = isinstance(cached, list) and len(cached) == 6
    if ok and cached[:3] == key:
        return cached
    with open(t, "rb") as f:
        if ok and cached[0] == st.st_ino and 0 < cached[3] <= st.st_size and tail_hash(f, cached[3]) == cached[4]:
            start, folders = cached[3], set(cached[5])
        else:
            start, folders = 0, set()
        f.seek(start)
        new = f.read(st.st_size - start)
        folders |= tx_cwds(new)  # a half-written last line counts too: protects more, never less
        upto = start + new.rfind(b"\n") + 1  # ...and is read again next time, once complete
        return key + [upto, tail_hash(f, upto) if upto else "", sorted(folders)]


def chat_folders(ctx: Ctx):
    """Folders Claude chats use. Returns (open_paths, archived_cli_ids, source_note)."""
    open_paths: set[str] = set()
    APP_WORKTREES.clear()
    archived_cli: set[str] = set()
    known_cli: set[str] = set()
    n_open = n_arch = n_bad = 0
    if CLAUDE_APP.exists():
        for f in CLAUDE_APP.glob("*/*/local_*.json"):
            try:
                d = json.loads(f.read_text())
            except Exception:
                n_bad += 1
                continue
            if not isinstance(d, dict) or "sessionId" not in d:
                continue
            cli = d.get("cliSessionId") or ""
            if isinstance(d.get("worktreePath"), str) and d["worktreePath"].startswith("/"):
                APP_WORKTREES.add(norm(d["worktreePath"]))
            known_cli.add(cli)
            if d.get("isArchived"):
                n_arch += 1
                archived_cli.add(cli)
                continue
            n_open += 1
            for k in ("cwd", "worktreePath", "originCwd"):
                v = d.get(k)
                if isinstance(v, str) and v.startswith("/"):
                    open_paths.add(real(v))
    # transcripts: chats the app does not know, or does not say are archived
    app_known = CLAUDE_APP.exists() and (n_open + n_arch) > 0 and n_bad == 0
    # without app records nothing says a chat is finished, so every transcript protects its folders
    cutoff = time.time() - cfg_int(ctx, "chat_days") * 86400 if app_known else 0
    n_tx = 0
    cache = load_tx_cache()
    seen: dict[str, list] = {}
    if CLAUDE_PROJECTS.exists():
        for proj in CLAUDE_PROJECTS.iterdir():
            if not proj.is_dir():
                continue
            for t in list(proj.glob("*.jsonl")) + list(proj.glob("*/subagents/*.jsonl")):
                chat_id = t.stem if t.parent == proj else t.parent.parent.name
                try:
                    st = t.stat()
                    if st.st_mtime < cutoff or chat_id in archived_cli:
                        continue
                    entry = tx_folders(t, st, cache.get(str(t)))
                except OSError:
                    continue
                seen[str(t)] = entry
                n_tx += 1
                open_paths.update(real_once(v) for v in entry[5])
    save_tx_cache(seen)
    note = (f"{n_open} open and {n_arch} archived chats in the Claude app, {n_tx} transcripts"
            if app_known else f"Claude app records missing or unreadable ({n_bad}); all {n_tx} transcripts protect their folders")
    return open_paths, note


def in_use_paths() -> set[str]:
    """Normalised paths a running program has open, or a running container mounts or was started from."""
    r = run(["lsof", "-n", "-P", "-Fn"], timeout=600, env={**os.environ, "LC_ALL": "en_US.UTF-8"})
    paths = {l[1:] for l in r.stdout.splitlines() if l.startswith("n/")}
    if r.returncode == 124 or len(paths) < 10:
        raise RuntimeError("could not list open files (lsof), so nothing can be judged unused; stopped this step")
    if have("docker") and run(["docker", "info"], timeout=20).returncode == 0:
        ids = run(["docker", "ps", "-q"], timeout=60).stdout.split()
        if ids:
            ins = run(["docker", "inspect", *ids], timeout=120)
            if ins.returncode != 0:
                raise RuntimeError("could not read running containers' mounts; stopped this step")
            for c in json.loads(ins.stdout or "[]"):
                for m in c.get("Mounts") or []:
                    if m.get("Source"):
                        paths.add(m["Source"])
                wd = ((c.get("Config") or {}).get("Labels") or {}).get("com.docker.compose.project.working_dir")
                if wd:
                    paths.add(wd)
    return {norm(p) if p.startswith("/") else p for p in paths}


def lock_owner_alive(reason: str):
    """None if not a Claude helper lock; True if its chat process runs; False if stale."""
    m = LOCK_RE.match(reason.strip())
    if not m:
        return None
    pid, start = int(m.group(1)), " ".join(m.group(2).split())
    try:
        want = dt.datetime.strptime(start, "%a %b %d %H:%M:%S %Y")
    except ValueError:
        return True  # cannot read the lock's time: treat its chat as open
    r = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True,
                       env={**os.environ, "TZ": "UTC", "LC_ALL": "C", "LANG": "C"})
    now = " ".join(r.stdout.split())
    if r.returncode != 0 and not now:
        return False  # no such process: the chat has exited
    try:
        return dt.datetime.strptime(now, "%a %b %d %H:%M:%S %Y") == want
    except ValueError:
        return True


# ----------------------------------------------------------------------------- worktrees
def discover_repos(ctx: Ctx, chat_paths: set[str]) -> dict[str, str]:
    """common git dir -> main worktree path, for every repo a chat or the config points at."""
    cands = set(chat_paths) | {real(p) for p in cfg_paths(ctx, "repos")}
    repos: dict[str, str] = {}
    seen_tops: set[str] = set()
    for c in sorted(cands):
        p = c
        while p and p != "/" and not os.path.isdir(p):
            p = os.path.dirname(p)
        if not p or p == "/" or p in seen_tops:
            continue
        top = git("rev-parse", "--path-format=absolute", "--git-common-dir", cwd=p)
        if top.returncode != 0:
            continue
        common = real(top.stdout.strip())
        seen_tops.add(p)
        try:
            if os.stat(common).st_uid != os.getuid():
                continue  # someone else's repository
        except OSError:
            continue
        if common in repos:
            continue
        lst = git("worktree", "list", "--porcelain", cwd=p).stdout
        first = lst.split("\n\n")[0]
        if "\nbare" in first or first.strip() == "bare":
            continue
        main = first.splitlines()[0][len("worktree "):] if first.startswith("worktree ") else ""
        if main:
            repos[common] = real(main)
    return repos


def worktrees(main: str):
    out = git("worktree", "list", "--porcelain", cwd=main).stdout
    for block in out.strip().split("\n\n")[1:]:
        e = {"path": "", "locked": None, "prunable": False, "detached": False, "branch": ""}
        for line in block.splitlines():
            if line.startswith("worktree "):
                e["path"] = line[9:]
            elif line == "locked" or line.startswith("locked "):
                e["locked"] = line[7:] if line.startswith("locked ") else ""
            elif line.startswith("prunable"):
                e["prunable"] = True
            elif line == "detached":
                e["detached"] = True
            elif line.startswith("branch "):
                e["branch"] = line[7:].removeprefix("refs/heads/")
        if e["path"]:
            yield e


def git_dir(wt: str) -> str:
    return real(git("rev-parse", "--absolute-git-dir", cwd=wt).stdout.strip())


def last_activity(wt: str, gd: str) -> float:
    ts = []
    for p in (os.path.join(gd, "logs/HEAD"), os.path.join(gd, "HEAD")):
        try:
            ts.append(os.stat(p).st_mtime)
        except OSError:
            pass
    try:
        with os.scandir(wt) as it:
            for e in it:
                try:
                    ts.append(e.stat(follow_symlinks=False).st_mtime)
                except OSError:
                    pass
    except OSError:
        pass
    return max(ts) if ts else 0.0


def ignored_keep_list(wt: str, cap_k: int):
    """Small ignored files worth keeping (e.g. .env). Returns (paths, total_k) or (None, total_k) if over cap."""
    r = git("ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--directory", cwd=wt)
    if r.returncode != 0:
        return None, -1
    keep, total = [], 0
    for rel in filter(None, r.stdout.split("\0")):
        full = os.path.join(wt, rel)
        is_dir = rel.endswith("/")
        if is_dir and os.path.lexists(os.path.join(full, ".git")):
            return None, -2  # a whole repository or worktree is hiding in ignored files
        if (is_dir and rel.rstrip("/").split("/")[-1] in HEAVY_IGNORED) or rel.endswith((".log", ".tsbuildinfo")):
            continue
        k = du_k(full) if os.path.isdir(full) else (os.lstat(full).st_size // 1024 if os.path.lexists(full) else 0)
        total += k
        keep.append(rel.rstrip("/"))
        if total > cap_k:
            return None, total
    return keep, total


def judge(ctx: Ctx, main: str, e: dict, protect_globs, never, chat_paths, open_files, clean_also=()):
    """Returns (verdict, reason, info). verdict: remove | keep."""
    wt = real(e["path"])
    if e["prunable"] or not os.path.isdir(wt):
        return "keep", "folder already gone (git worktree prune tidies it)", {}
    if under(wt, never):
        return "keep", "under a 'never' path", {}
    if matches(wt, protect_globs) or matches(e["path"], protect_globs):
        return "keep", "protected in config", {}
    wn = norm(wt)
    claude_made = ("/.claude/worktrees/" in wn or wn in APP_WORKTREES
                   or (e["locked"] is not None and LOCK_RE.match(e["locked"].strip()) is not None))
    if not claude_made and not matches(wt, clean_also):
        return "keep", "not made by Claude (add it to clean_also in settings to include it)", {}
    if any(inside(p, wn) for p in chat_paths):
        return "keep", "a Claude chat works in it", {}
    if any(inside(p, wn) for p in open_files):
        return "keep", "a running program or container is using it", {}
    stale_lock = False
    if e["locked"] is not None:
        alive = lock_owner_alive(e["locked"])
        if alive is None:
            return "keep", f"locked ({e['locked'] or 'no reason given'})", {}
        if alive:
            return "keep", "its chat is still open (helper-agent lock)", {}
        stale_lock = True
    gd = git_dir(wt)
    if not gd or not os.path.isdir(gd):
        return "keep", "cannot read its git data", {}
    for f in IN_PROGRESS:
        if os.path.exists(os.path.join(gd, f)):
            return "keep", f"a {f.lower().replace('_', ' ')} is in progress", {}
    if os.path.exists(os.path.join(wt, ".gitmodules")) or os.path.isdir(os.path.join(gd, "modules")):
        return "keep", "has submodules (their history lives inside this worktree's git data)", {}
    if os.path.exists(os.path.join(gd, "info/sparse-checkout")) and \
            git("config", "--bool", "core.sparseCheckout", cwd=wt).stdout.strip() == "true":
        return "keep", "sparse checkout", {}
    flags = git("ls-files", "-v", cwd=wt).stdout
    if any(l[:1].islower() or l.startswith("S ") for l in flags.splitlines()):
        return "keep", "has files git is told to ignore changes to (skip-worktree / assume-unchanged)", {}
    st = git("status", "--porcelain=v1", "--ignore-submodules=none", cwd=wt)
    if st.returncode != 0:
        return "keep", "git status failed", {}
    if st.stdout.strip():
        return "keep", f"{len(st.stdout.splitlines())} uncommitted or untracked files", {}
    head = git("rev-parse", "--verify", "-q", "HEAD", cwd=wt).stdout.strip()
    if not head:
        return "keep", "no commit yet", {}
    on_remote = git("for-each-ref", "--count=1", "--contains", head, "--format=%(refname)", "refs/remotes", cwd=wt).stdout.strip()
    if not on_remote:
        return "keep", "has commits that are on no remote", {}
    own_refs = git("for-each-ref", "--format=%(refname)", "refs/worktree", "refs/bisect", cwd=wt).stdout.strip()
    if own_refs:
        return "keep", "has refs of its own (refs/worktree or bisect)", {}
    lost = reflog_only_commits(wt, gd)
    if lost is None:
        return "keep", "too many commits only its history log remembers", {}
    idle_h = (time.time() - last_activity(wt, gd)) / 3600
    if idle_h < cfg_int(ctx, "idle_hours"):
        return "keep", f"used {idle_h:.0f}h ago", {}
    cap_k = cfg_int(ctx, "ignored_backup_mb") * 1024
    keep_files, total_k = ignored_keep_list(wt, cap_k)
    if keep_files is None:
        why = {-1: "could not list its ignored files", -2: "a git repository sits inside its ignored files"}.get(
            total_k, f"over {cap_k // 1024} MB of ignored files that are not build output")
        return "keep", why, {}
    return "remove", f"clean, all commits on a remote, idle {idle_h / 24:.0f}d", {
        "head": head, "gd": gd, "stale_lock": stale_lock, "keep_files": keep_files, "lock": e["locked"], "lost": lost}


def reflog_only_commits(wt: str, gd: str):
    """Commits only this worktree's history log (reflog) remembers, e.g. after an amend or reset.
    They would vanish with the worktree, so they get backup refs. None if there are too many."""
    try:
        shas = {l.split()[1] for l in Path(gd, "logs/HEAD").read_text(errors="replace").splitlines() if len(l.split()) > 1}
    except OSError:
        return []
    shas = {x for x in shas if re.fullmatch(r"[0-9a-f]{40,64}", x) and not set(x) == {"0"}}
    if not shas:
        return []
    present = [x for x in sorted(shas)
               if subprocess.run(["git", "cat-file", "-e", x + "^{commit}"], cwd=wt, capture_output=True).returncode == 0]
    if not present:
        return []
    out = subprocess.run(["git", "rev-list", "--stdin", "--not", "--all"], cwd=wt, capture_output=True, text=True,
                         input="\n".join(present) + "\n")
    if out.returncode != 0:
        return None
    tips = sorted(set(present) & set(out.stdout.split()))
    return tips if len(tips) <= 50 else None


def backup_name(main: str, wt: str) -> str:
    base = os.path.dirname(main)
    rel = os.path.relpath(wt, base) if wt.startswith(base + "/") else wt.strip("/")
    clean = re.sub(r"[^A-Za-z0-9._/-]", "_", rel)
    clean = re.sub(r"/+", "/", "/".join(seg.strip(".") or "_" for seg in clean.split("/")))
    return f"{clean}-{hashlib.sha1(wt.encode()).hexdigest()[:8]}"


def remove_worktree(ctx: Ctx, main: str, wt: str, info: dict, chat_paths, open_files) -> str | None:
    """Re-checks, backs up, removes. Returns an error string or None."""
    gd = info["gd"]
    wn = norm(wt)
    if any(inside(p, wn) for p in chat_paths):
        return "a chat started using it"
    if any(inside(p, wn) for p in open_files):
        return "a program started using it"
    # re-check right before removing: another chat may have started using it since the scan
    if git("status", "--porcelain=v1", cwd=wt).stdout.strip():
        return "changed since the scan"
    if git("rev-parse", "HEAD", cwd=wt).stdout.strip() != info["head"]:
        return "moved since the scan"
    if (time.time() - last_activity(wt, gd)) / 3600 < cfg_int(ctx, "idle_hours"):
        return "used since the scan"
    lockf = os.path.join(gd, "locked")
    now_lock = Path(lockf).read_text().strip() if os.path.exists(lockf) else None
    was_lock = info["lock"].strip() if info["lock"] is not None else None
    if now_lock != was_lock:
        return "lock changed since the scan"
    keep_files, _ = ignored_keep_list(wt, cfg_int(ctx, "ignored_backup_mb") * 1024)
    if keep_files is None:
        return "its ignored files changed since the scan"
    info["keep_files"] = keep_files
    lost = reflog_only_commits(wt, gd)
    if lost is None:
        return "could not check its history log"
    name = backup_name(main, wt)
    ref = f"refs/backup/disk-cleanup/{ctx.today}/{name}"
    n = 1
    while git("rev-parse", "-q", "--verify", ref, cwd=main).returncode == 0:
        n += 1
        ref = f"refs/backup/disk-cleanup/{ctx.today}/{name}-{n}"
    if git("update-ref", ref, info["head"], "", cwd=main).returncode != 0:  # "" = create only
        return "could not write backup ref"
    for i, sha in enumerate(lost):
        if git("update-ref", f"{ref}-history-{i}", sha, "", cwd=main).returncode != 0:
            return "could not write backup ref for a commit only its history log had"
    if info["keep_files"]:
        dest = STATE / "backups" / ctx.today / (name.replace("/", "__") + ".tgz")
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            with tarfile.open(dest, "w:gz") as tf:
                for rel in info["keep_files"]:
                    tf.add(os.path.join(wt, rel), arcname=rel)
        except Exception as ex:
            return f"could not back up ignored files ({ex})"
    if info["stale_lock"]:
        git("worktree", "unlock", wt, cwd=main)
    CRITICAL[0] = True  # a stop request waits until git has finished removing this one
    try:
        r = git("worktree", "remove", "--force", wt, cwd=main)
    finally:
        CRITICAL[0] = False
    if r.returncode != 0:
        partial = " (partly removed)" if not os.path.isdir(os.path.join(wt, ".git")) and os.path.isdir(wt) else ""
        return (r.stderr.strip().splitlines() or ["git refused"])[-1] + partial
    if STOP[0]:
        raise SystemExit(130)
    return None


def step_worktrees(ctx: Ctx):
    step("Worktrees: clean, every commit on a remote, unused, and no chat or program using them")
    chat_raw, note = chat_folders(ctx)
    chat_paths = {norm(p) for p in chat_raw}
    say(note)
    protect = cfg_paths(ctx, "protect")
    never = [real(p) for p in cfg_paths(ctx, "never")]
    open_files = in_use_paths()
    repos = discover_repos(ctx, chat_raw)
    say(f"{len(repos)} repositories: " + ", ".join(tilde(m) for m in sorted(repos.values())))
    plan, kept = [], {}
    for common, main in sorted(repos.items(), key=lambda kv: kv[1]):
        for e in worktrees(main):
            v, why, info = judge(ctx, main, e, protect, never, chat_paths, open_files, cfg_paths(ctx, "clean_also"))
            if v == "remove":
                plan.append((main, real(e["path"]), why, info))
            else:
                kept.setdefault(why if not why.startswith("used ") else "used in the last day", []).append(e["path"])
    sizes = {wt: du_k(wt) for _, wt, _, _ in plan}
    say(f"to remove: {len(plan)} worktrees, {gb(sum(sizes.values()))}")
    for main, wt, why, info in plan:
        extra = f"; saves {len(info['keep_files'])} ignored files" if info["keep_files"] else ""
        extra += "; its chat has closed" if info["stale_lock"] else ""
        extra += f"; backs up {len(info['lost'])} commits only its history had" if info["lost"] else ""
        say(f"  {gb(sizes[wt]):>8}  {tilde(wt)}  ({why}{extra})")
    say("kept: " + "; ".join(f"{len(v)} {k}" for k, v in sorted(kept.items(), key=lambda kv: -len(kv[1]))))
    if not ctx.apply:
        return
    done = 0
    # fresh look just before removing: chats and programs may have moved in since the scan
    chat_raw, _ = chat_folders(ctx)
    chat_paths = {norm(p) for p in chat_raw}
    open_files = in_use_paths()
    for main, wt, why, info in plan:
        if STOP[0]:
            raise SystemExit(130)
        err = remove_worktree(ctx, main, wt, info, chat_paths, open_files)
        if err:
            say(f"  kept {tilde(wt)}: {err}")
        else:
            done += 1
            ctx.removed_k += sizes[wt]
    say(f"removed {done}; backup refs under refs/backup/disk-cleanup/{ctx.today}/ in each repository")


# ----------------------------------------------------------------------------- docker
def step_docker(ctx: Ctx):
    step("Docker: stacks whose project folder is gone, untagged images, old build cache")
    if not have("docker") or run(["docker", "info"], timeout=20).returncode != 0:
        say("Docker is not running, skipped")
        return
    ids = run(["docker", "ps", "-aq"], timeout=60).stdout.split()
    ins = run(["docker", "inspect", *ids], timeout=300) if ids else None
    if ins is not None and ins.returncode != 0:
        say("could not read containers, skipped")
        return
    projects: dict[str, list[dict]] = {}
    for c in json.loads(ins.stdout) if ins else []:
        labels = (c.get("Config") or {}).get("Labels") or {}
        p = labels.get("com.docker.compose.project")
        if p:
            projects.setdefault(p, []).append({"id": c["Id"][:12], "state": (c.get("State") or {}).get("Status", ""),
                                               "dir": labels.get("com.docker.compose.project.working_dir", "")})
    seen_file = STATE / "docker-gone.json"
    try:
        seen = json.loads(seen_file.read_text())
    except Exception:
        seen = {}
    now = time.time()
    gone, first_sight = [], {}
    for p, cs in sorted(projects.items()):
        dirs = {c["dir"] for c in cs}
        if all(d and d.startswith(str(HOME) + "/") and not os.path.exists(d) for d in dirs):
            if any(c["state"] == "running" for c in cs):
                say(f"running stack of a deleted folder, left alone: {p}")
                continue
            first_sight[p] = seen.get(p, now)
            if now - first_sight[p] >= 3600:
                gone.append(p)  # seen gone on an earlier run at least an hour ago
    seen_file.write_text(json.dumps(first_sight))
    waiting = len(first_sight) - len(gone)
    say(f"stopped stacks of deleted folders: {len(gone)}" + (f" ({', '.join(gone[:8])})" if gone else "")
        + (f"; {waiting} more seen for the first time, removed on a later run" if waiting else "")
        + ". Their volumes are kept.")
    if ctx.apply:
        for p in gone:
            ids = [c["id"] for c in projects[p]]
            run(["docker", "rm", *ids], timeout=300)
            q = run(["docker", "network", "ls", "-q", "--filter", f"label=com.docker.compose.project={p}"]).stdout.split()
            if q:
                run(["docker", "network", "rm", *q], timeout=300)
            imgs = run(["docker", "image", "ls", "-q", "--filter", f"label=com.docker.compose.project={p}"]).stdout.split()
            if imgs:
                run(["docker", "image", "rm", *sorted(set(imgs))], timeout=300)
        out = run(["docker", "image", "prune", "-f"], timeout=600).stdout.strip().splitlines()
        say(f"untagged images: {out[-1] if out else 'none'}")
        out = run(["docker", "builder", "prune", "-f", "--filter", "until=168h"], timeout=600).stdout.strip().splitlines()
        say(f"build cache older than 7 days: {out[-1] if out else 'none'}")
    else:
        n = len(run(["docker", "images", "-qf", "dangling=true"]).stdout.split())
        say(f"untagged images: {n}; build cache older than 7 days would be pruned")


# ----------------------------------------------------------------------------- agent runs
def step_runs(ctx: Ctx):
    dirs = [Path(p) for p in cfg_paths(ctx, "run_dirs") if os.path.isdir(p)]
    if not dirs:
        return
    days = cfg_int(ctx, "run_days")
    step(f"Agent run workspaces older than {days} days whose run has finished")
    never = [real(p) for p in cfg_paths(ctx, "never")]
    cutoff = time.time() - days * 86400
    chat_raw, _ = chat_folders(ctx)
    busy = {norm(p) for p in chat_raw} | in_use_paths()
    picks = []
    for d in dirs:
        for run_dir in d.iterdir():
            ws = run_dir / "workspace"
            if not ws.is_dir() or (ws / ".git").exists() or under(real(ws), never):
                continue  # a git worktree is judged by the worktree step
            if ws.stat().st_mtime > cutoff:
                continue
            try:
                s = json.loads((run_dir / "state.json").read_text())
            except Exception:
                continue  # nothing says the run has finished
            if not s.get("finished"):
                continue
            pid = int(s.get("controller_pid") or 0)
            if pid:
                try:
                    os.kill(pid, 0)
                    continue  # still running
                except PermissionError:
                    continue  # exists, someone else's: treat as running
                except OSError:
                    pass
            wsn = norm(str(ws))
            if any(inside(b, wsn) for b in busy):
                continue
            picks.append(ws)
    k = du_k(*picks) if picks else 0
    say(f"{len(picks)} workspaces, {gb(k)} (each run's brief and record are kept)")
    if ctx.apply:
        for ws in picks:
            shutil.rmtree(ws, ignore_errors=True)
        ctx.removed_k += k


# ----------------------------------------------------------------------------- your own commands
def step_commands(ctx: Ctx):
    key = "after_clean" if ctx.apply else "after_preview"
    raw = ctx.cfg.get("commands", key, fallback="")
    cmds = [l.strip() for l in raw.splitlines() if l.strip() and not l.strip().startswith("#")]
    if not cmds:
        return
    step(f"Your own commands ({key} in settings)")
    for c in cmds:
        if STOP[0]:
            raise SystemExit(130)
        say(f"$ {c}")
        r = run(["/bin/sh", "-c", c], cwd=str(HOME), timeout=1800)
        for l in (r.stdout + r.stderr).strip().splitlines()[-20:]:
            say("  " + l[:150])
        if r.returncode:
            say(f"  exit {r.returncode}")


# ----------------------------------------------------------------------------- report
def step_report(ctx: Ctx):
    step("For you to decide (never removed)")
    paths = [HOME / ".codex", HOME / ".colima", HOME / "Library/Containers/com.docker.docker",
             HOME / ".gradle", HOME / "Library/Developer/CoreSimulator"] + [Path(p) for p in cfg_paths(ctx, "report")]
    # these are only reported, so a size measured within a day is good enough (du on them is slow)
    f = STATE / "report-sizes.json"
    try:
        known = json.loads(f.read_text())
        known = known if isinstance(known, dict) else {}
    except Exception:
        known = {}
    now, rows, keep = time.time(), [], {}
    for p in paths:
        if not os.path.exists(p):
            continue
        e = known.get(str(p))
        if (isinstance(e, list) and len(e) == 2 and all(isinstance(x, (int, float)) for x in e)
                and 0 <= now - e[1] < 86400):
            k, at = int(e[0]), e[1]
        else:
            k, at = du_k(p), now
        keep[str(p)] = [k, at]
        rows.append((k, p, at))
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        f.with_suffix(".tmp").write_text(json.dumps(keep))
        os.replace(f.with_suffix(".tmp"), f)
    except OSError:
        pass
    for k, p, at in sorted(rows, key=lambda r: -r[0]):
        if k > 1048576:
            age = int((now - at) // 3600)
            say(f"{gb(k):>9}  {tilde(str(p))}" + (f"  (measured {age} h ago)" if age else ""))
    say("Chat transcripts are never touched. Archive finished chats in the Claude app so their worktrees can go.")


def main() -> int:
    apply = "--apply" in sys.argv
    if "--init-config" in sys.argv:
        load_config()
        print(CONFIG)
        return 0
    LOGS.mkdir(parents=True, exist_ok=True)
    STATE.mkdir(parents=True, exist_ok=True)
    lockf = open(STATE / "run.lock", "w")
    try:
        fcntl.flock(lockf, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("Another clean-up is already running.", file=sys.stderr)
        return 3
    signal.signal(signal.SIGTERM, on_term)
    signal.signal(signal.SIGINT, on_term)
    stamp = dt.datetime.now().strftime("%Y-%m-%d-%H%M%S")
    log = LOGS / f"{stamp}-{'apply' if apply else 'preview'}.log"
    tee = subprocess.Popen(["tee", str(log)], stdin=subprocess.PIPE, text=True)
    sys.stdout = sys.stderr = tee.stdin
    last = LOGS / "last.log"
    try:
        if last.is_symlink() or last.exists():
            last.unlink()
        last.symlink_to(log)
    except OSError:
        pass
    ctx = Ctx(apply)
    start = free_k()
    print(f"Disk clean-up, {'apply' if apply else 'preview'}, {dt.datetime.now():%a %d %b %Y %H:%M}. Free: {gb(start)}")
    print(f"Settings: {tilde(str(CONFIG))}")
    if not apply:
        print("(preview: nothing is changed)")
    rc = 0
    steps = {"caches": step_caches, "xcode": step_xcode_brew, "worktrees": step_worktrees, "commands": step_commands,
             "docker": step_docker, "runs": step_runs, "report": step_report}
    only = [x.strip() for x in os.environ.get("DC_STEPS", "").split(",") if x.strip()]
    times = []
    for name in (only or list(steps)):
        if STOP[0]:
            raise SystemExit(130)
        t0 = time.monotonic()
        try:
            steps[name](ctx)
        except SystemExit:
            raise
        except Exception as ex:
            rc = 1
            say(f"step failed: {type(ex).__name__}: {ex}")
        took = time.monotonic() - t0
        times.append(f"{name} {took:.0f}s")
        say(f"(took {took:.1f}s)")
    end = free_k()
    print()
    print("Time per step: " + ", ".join(times))
    print(f"Done. Free: {gb(start)} -> {gb(end)}" if apply else f"Preview done. Free: {gb(end)}.")
    print(f"Log: {log}")
    sys.stdout.flush()
    tee.stdin.close()
    tee.wait()
    return rc


if __name__ == "__main__":
    sys.exit(main())
