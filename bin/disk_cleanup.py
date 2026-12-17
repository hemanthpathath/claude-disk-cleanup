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

import argparse
import configparser
import datetime as dt
import fcntl
import fnmatch
import glob
import json
import os
import re
import shutil
import shlex
import signal
import stat
import uuid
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
FINISHED_TAGS = Path(os.environ.get("DC_FINISHED_TAGS", str(HOME / ".claude/finished-chats")))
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
# Go and golangci-lint cache entries unused this many hours are removed (minimum 2).
# Go refreshes an entry's time when it is used and its time is over an hour old, so an entry
# older than this has not been used by any build since; a removed entry only means a rebuild.
go_idle_hours = 3
# Legacy settings retained for compatibility; run/Xcode/Docker data is report-only.
run_days = 14
cache_wipe_min_gb = 5
# Ignored files (like .env) larger than this in total keep a worktree, rather than being lost.
ignored_backup_mb = 50
# A chat left open (not archived) but unused this many days no longer protects its worktree; the worktree
# must still be clean, idle, unused by any program and have every commit on a remote. 0 = open chats
# always protect.
open_chat_idle_days = 14
# A scheduled run removes at most this many worktrees; if more qualify it removes none and says so.
scheduled_max_worktrees = 10
# A chat that ran its end-of-work clean-up (the finish-chat skill) leaves a tag for its folder in
# ~/.claude/finished-chats. A tag is a reason to look, never permission: it counts only while it still fits
# the folder (same branch and commit, nothing touched since it was written), and every other rule still
# applies. For a tagged folder: the idle_hours wait becomes this many minutes; a chat record left open no
# longer protects it (a running program still does); work that landed by squash is recognised by comparing
# its content with the server's main branch as last fetched; and in tagged folders that must still be kept,
# the reinstallable folders (regenerable, below) are removed. 0 = ignore tags.
finished_grace_minutes = 15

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
# Agent run folders are report-only; finished runs may contain unique output.
#   e.g.  ~/.local/share/my-agent/runs
run_dirs =
# Exact generated-output paths inside retained worktrees to measure, never delete automatically.
# e.g. ~/code/app/workspace-1/apps/web/.next
generated_outputs =
# Ignored folders with these exact names count as reinstallable, so they are neither archived nor counted
# toward ignored_backup_mb when a worktree is retired (they are still searched for nested repositories).
# node_modules counts only with a package-manager marker (.modules.yaml or .package-lock.json) and no
# unsaved pnpm patches. Leave empty to archive every ignored file.
regenerable =
    node_modules
    .next
    .turbo
    __pycache__
    .pytest_cache
    .mypy_cache
    .ruff_cache

[alerts]
# Worktrees holding work that is on no remote (uncommitted files or unpushed commits) are never removed,
# so they are the one thing that can grow unnoticed. Every report lists them with their sizes; when
# together they use more than this many GB, a scheduled run also sends a notification. 0 = never notify.
unpushed_work_gb = 20

[commands]
# Shell commands run right after the worktree step (before Docker), one per line, from your home folder.
# Use them for tools that clean up after themselves (dev databases, Docker stacks of a dev tool).
# after_clean runs on every Clean up you start; after_preview on every Preview. Writing a command here
# is the opt-in. Commands bypass this app's safety rules: review each one, and never use database or
# volume deletion commands without a separate reviewed plan.
#   e.g.  after_clean   = cd ~/code/myrepo && mytool gc --yes
#         after_preview = cd ~/code/myrepo && mytool gc --dry-run
after_clean =
after_preview =
# The daily scheduled clean-up runs nobody is watching, so it skips these commands unless this is yes.
run_when_scheduled = no
# Commands the daily scheduled clean-up does run, one per line, whatever run_when_scheduled says. List only
# ones that are safe with nobody watching.
after_scheduled =
"""

APP_WORKTREES: set[str] = set()
CHAT_LAST_USE: dict[str, float] = {}  # normalised folder -> last use of any chat that names it (set by chat_folders)
TAG_TAIL_S = 300  # a chat's closing words after its clean-up tagged the folder do not count as new use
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
    def __init__(self, apply: bool, options=None):
        self.apply = apply
        self.cfg = load_config()
        self.today = dt.date.today().isoformat()
        self.removed_k = 0
        self.worktrees_removed: list[str] = []
        self.held_work = None  # (count, GB, alert limit in GB) of worktrees kept for work that is on no remote
        self.options = options or argparse.Namespace(retire_worktrees=False, docker_cleanup=False,
            run_hooks=False, idle_caches=False, builds_paused=False, refresh_report=False)
        self.scheduled = bool(getattr(self.options, "scheduled", False))
        self.errors = 0
        self.run_id = dt.datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:8]
        self._journal = None
        self._unsynced = 0
        self._never_roots = None

    def record(self, path, status, sync=True, **details):
        """Append to the action journal. Every line reaches the OS before the action it describes;
        sync=False (cache files, where a lost line only hides a deleted cache entry) syncs to disk
        every 1000 lines and at the end of the run instead of after each line."""
        if self._journal is None:
            STATE.mkdir(parents=True, exist_ok=True)
            self._journal = (STATE / (self.run_id + "-actions.jsonl")).open("a")
        self._journal.write(json.dumps(dict(path=str(path), status=status, **details)) + "\n")
        self._journal.flush()
        self._unsynced += 1
        if sync or self._unsynced >= 1000:
            self.sync_journal()

    def sync_journal(self):
        if self._journal is not None and self._unsynced:
            os.fsync(self._journal.fileno())
            self._unsynced = 0

    def never_roots(self):
        """Resolved 'never' paths, worked out once per run (a glob per file was most of the cache step)."""
        if self._never_roots is None:
            self._never_roots = [norm(real(x)) for pattern in cfg_paths(self, "never")
                                 for x in (glob.glob(pattern) or [pattern])]
        return self._never_roots

    def fail(self, path, message):
        self.errors += 1
        self.record(path, "error", message=message)
        say(f"failed {tilde(str(path))}: {message}")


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
    return f"{k / 1048576:.1f} GiB"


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
GO_ENTRY = re.compile(r"[0-9a-f]{64}-[ad]")
BUILD_TOOLS = {"go", "compile", "link", "golangci-lint", "golangci-lint-v2", "gopls",
               "xcodebuild", "XCBBuildService", "swift-frontend", "clang", "clang++", "make", "ninja",
               "npm", "pnpm", "yarn", "pip", "pip3", "uv", "brew", "node", "dart", "flutter",
               "cargo", "rustc", "gradle", "java", "turbo", "next"}


def process_activity(tools=None) -> list[str]:
    """Inspect command names and known package-manager launchers; never print argv."""
    tools = BUILD_TOOLS if tools is None else tools
    result = run(["ps", "-axo", "pid=,comm="], timeout=30)
    if result.returncode or not result.stdout.strip():
        raise RuntimeError("cannot inspect running build processes")
    arguments = run(["ps", "-axo", "pid=,args="], timeout=30)
    if arguments.returncode:
        raise RuntimeError("cannot inspect package-manager arguments")
    argv_by_pid = {}
    for line in arguments.stdout.splitlines():
        fields = line.strip().split(None, 1)
        if len(fields) == 2 and fields[0].isdigit():
            argv_by_pid[int(fields[0])] = fields[1]
    found = []
    for line in result.stdout.splitlines():
        fields = line.strip().split(None, 1)
        if len(fields) < 2 or not fields[0].isdigit():
            raise RuntimeError("cannot parse running build processes")
        if int(fields[0]) == os.getpid():
            continue
        name = Path(fields[1]).name
        argv = argv_by_pid.get(int(fields[0]), "")
        python = re.fullmatch(r"python(?:[0-9]+(?:\.[0-9]+)*)?", name, re.IGNORECASE) is not None
        if (name in {"node", "uv"} or python) and not argv:
            raise RuntimeError("process changed while inspecting package-manager activity")
        try:
            tokens = shlex.split(argv)
        except ValueError:
            if name in {"node", "uv"} or python:
                raise RuntimeError("cannot parse package-manager process arguments")
            tokens = []
        if name in tools:
            found.append(name)
        elif name == "node":
            for manager in tools & {"npm", "pnpm", "yarn"}:
                if re.search(r"(?:^|[/ ])" + manager + r"(?:\.c?js|[-/]cli\.js|[ /]|$)", argv):
                    found.append(manager)
        elif name == "uv" and "pip" in tools and any(t in {"pip", "sync", "add", "remove", "lock"} for t in tokens[1:]):
            found.append("uv package operation")
        elif python and "pip" in tools:
            module = any(tokens[i:i+2] == ["-m", "pip"] for i in range(len(tokens)-1))
            script = any(re.fullmatch(r"pip(?:[0-9]+(?:\.[0-9]+)*)?", Path(t).name) for t in tokens[1:])
            if module or script:
                found.append("pip via Python")
    return sorted(set(found))


def cache_tools(root: Path):
    if root.name in {"go-build", "golangci-lint"} or (root / "README").is_file():
        return {"go", "compile", "link", "golangci-lint", "golangci-lint-v2", "gopls"}
    if "pip" in root.parts:
        return {"pip", "pip3"}
    return {"npm", "pnpm", "yarn"}


def path_protected(ctx: Ctx, path: Path) -> bool:
    """Protect ancestors too: deleting a parent must not erase a nested never path."""
    p = norm(str(path))
    return any(inside(p, r) or inside(r, p) for r in ctx.never_roots())


def root_has_alias(path: Path):
    return any(p.is_symlink() for p in [path, *path.parents])


def ensure_idle(path: Path, tools=None):
    if root_has_alias(path):
        raise RuntimeError("cache root contains a symlink")
    active = process_activity(cache_tools(path) if tools is None else tools)
    if active:
        raise RuntimeError("build/package processes active: " + ", ".join(active))
    busy = in_use_paths()
    pn = norm(str(path))
    if path_busy(str(path), busy):
        raise RuntimeError("a running program or container uses this folder")


def file_identity(st):
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def go_cache_scan(root: Path, minutes: int) -> tuple[list[tuple[str, int]], int]:
    """Old entries of a Go-style hash cache. Its 256 two-letter folders are read in parallel (the system calls
    release the GIL); an error in any folder aborts the scan rather than silently skipping that folder."""
    from concurrent.futures import ThreadPoolExecutor
    cutoff = time.time() - minutes * 60
    device = root.stat().st_dev

    def scan(directory: Path):
        old, used = [], 0
        try:
            names = list(directory.iterdir())
        except FileNotFoundError:
            return old, used  # Go removed this folder since the listing: nothing in it to clean
        for p in names:
            try:
                st = p.lstat()
            except FileNotFoundError:
                continue
            if st.st_dev != device:
                continue
            used += st.st_blocks * 512
            if (stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and GO_ENTRY.fullmatch(p.name)
                    and p.name.startswith(directory.name) and max(st.st_mtime, st.st_ctime) < cutoff):
                old.append((str(p), st.st_blocks * 512))
        return old, used

    dirs = [d for d in root.iterdir()
            if not d.is_symlink() and d.is_dir() and d.stat().st_dev == device and re.fullmatch(r"[0-9a-f]{2}", d.name)]
    old, used = [], 0
    with ThreadPoolExecutor(max_workers=8) as pool:
        for o, u in pool.map(scan, sorted(dirs)):  # map re-raises a worker's exception here
            old.extend(o)
            used += u
    return old, used // 1024


def remove_if_still_old(p: str, minutes: int, expected=None) -> int | None:
    path = Path(p)
    st = path.lstat()
    if (path.is_symlink() or not stat.S_ISREG(st.st_mode) or st.st_nlink != 1
            or max(st.st_mtime, st.st_ctime) >= time.time() - minutes * 60
            or (expected is not None and file_identity(st) != expected)):
        return None
    path.unlink()
    return st.st_blocks * 512


def clean_files(ctx, root, entries, minutes=0, gate=True):
    """Exact regular-file cleanup. Recheck activity before each bounded batch and identity per file."""
    snapshots = []
    device = root.stat().st_dev
    for p, _ in entries:
        try:
            st = Path(p).lstat()
            if st.st_dev == device:
                snapshots.append((Path(p), file_identity(st)))
        except FileNotFoundError:
            continue
    if gate:
        ensure_idle(root)
    # Folder checks once per folder, not per file. A folder swapped for a symlink after this check still cannot
    # redirect a removal: each file's device, inode, size and times must match its snapshot (identity).
    folder_ok: dict[Path, bool] = {}
    for i, (p, identity) in enumerate(snapshots):
        if STOP[0]:
            raise SystemExit(130)
        if gate and i % 100 == 0:
            ensure_idle(root)
        try:
            parent = p.parent
            if parent not in folder_ok:
                folder_ok[parent] = (not root_has_alias(parent) and Path(real(parent)) == parent
                                     and not path_protected(ctx, parent))
            if not folder_ok[parent] or p.is_symlink():
                continue
            ctx.record(p, "intent", sync=False, identity=identity)
            n = remove_if_still_old(str(p), minutes, identity)
            if n is not None:
                ctx.removed_k += n // 1024
                ctx.record(p, "removed", sync=False, allocated_bytes=n)
            else:
                ctx.record(p, "kept", sync=False, reason="identity/age changed")
        except FileNotFoundError:
            ctx.record(p, "kept", sync=False, reason="disappeared concurrently")
        except OSError as ex:
            ctx.fail(p, str(ex))
    ctx.sync_journal()


def step_caches(ctx: Ctx):
    step("Verified build and download caches")
    gocache = run(["go", "env", "GOCACHE"]).stdout.strip() if have("go") else ""
    roots = [("Go build cache", Path(gocache))] if gocache else []
    roots.append(("golangci-lint cache", HOME / "Library/Caches/golangci-lint"))
    for name, root in roots:
        if not root.is_dir() or root_has_alias(root) or not (root / "README").is_file() or path_protected(ctx, root):
            continue
        minutes = 0 if ctx.options.idle_caches else max(2, cfg_int(ctx, "go_idle_hours")) * 60
        entries, total = go_cache_scan(root, minutes)
        say(f"{name}: {gb(sum(n for _, n in entries)//1024)} unused for {minutes // 60}h+ of {gb(total)}")
        # Go trims its own cache while other builds run, and a missing entry is just a cache miss, so
        # removing entries past the age floor needs no 'is any Go program running' gate. Only the
        # recent-entry reset (--idle-caches) needs builds to be idle.
        if ctx.options.idle_caches:
            try:
                ensure_idle(root)
            except RuntimeError as ex:
                say(f"{name}: kept ({ex})")
                continue
        if ctx.apply:
            clean_files(ctx, root, entries, minutes, gate=ctx.options.idle_caches)
    # Registry metadata and HTTP downloads are disposable; installed packages and unknown cache data are not.
    for name, root in [("pnpm registry metadata", HOME / "Library/Caches/pnpm/metadata-v1.3"),
                       ("pip HTTP downloads", HOME / "Library/Caches/pip/http-v2"),
                       ("npm downloaded content", HOME / ".npm/_cacache/content-v2")]:
        if not root.is_dir() or root_has_alias(root) or path_protected(ctx, root):
            continue
        entries = []
        device = root.stat().st_dev
        for base, dirs, files in os.walk(root, followlinks=False):
            dirs[:] = [d for d in dirs if not Path(base, d).is_symlink() and Path(base, d).stat().st_dev == device]
            for filename in files:
                p = Path(base, filename)
                try:
                    st = p.lstat()
                except FileNotFoundError:
                    continue
                if st.st_dev != device or not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or max(st.st_mtime, st.st_ctime) >= time.time()-7*86400:
                    continue
                if name.startswith("pnpm"):
                    if p.suffix != ".json":
                        continue
                    try:
                        data = json.loads(p.read_text())
                        if not isinstance(data, dict) or not {"name", "versions", "dist-tags"} <= data.keys():
                            continue
                    except (ValueError, OSError):
                        continue
                elif name.startswith("pip") and not re.fullmatch(r"[0-9a-f]{56}(\.body)?", filename):
                    continue
                elif name.startswith("npm") and not re.fullmatch(r"[0-9a-f]+", filename):
                    continue
                entries.append((str(p), st.st_blocks*512))
        say(f"{name}: {len(entries)} old files, {gb(sum(n for _,n in entries)//1024)}")
        try:
            ensure_idle(root)
        except RuntimeError as ex:
            say(f"kept ({ex})")
            continue
        if ctx.apply:
            clean_files(ctx, root, entries, 7*24*60)


def step_xcode_brew(ctx: Ctx):
    step("Xcode and Homebrew (report only)")
    # Parent mtimes do not establish inactivity; simulator devices may contain unique databases.
    dd = HOME / "Library/Developer/Xcode/DerivedData"
    if dd.exists():
        say(f"DerivedData: {gb(du_k(dd))}; retained. Use an exact reviewed path in an idle build window.")
    say("Simulator devices and runtime images are retained, including unavailable devices.")
    if have("brew"):
        result = run(["brew", "--cache"], timeout=60)
        if result.returncode == 0 and result.stdout.strip():
            say(f"Homebrew downloads: {tilde(result.stdout.strip())}; retained for explicit package-manager cleanup.")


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
    CHAT_LAST_USE.clear()

    def used(folders, when):
        for f in folders:
            CHAT_LAST_USE[norm(f)] = max(CHAT_LAST_USE.get(norm(f), 0.0), when)
    archived_cli: set[str] = set()
    known_cli: set[str] = set()
    open_chats = []  # (cli ids, folders, last use from the record) for chats not archived
    n_open = n_arch = n_bad = 0
    now = time.time()
    if CLAUDE_APP.exists():
        for f in CLAUDE_APP.glob("*/*/local_*.json"):
            try:
                d = json.loads(f.read_text())
                mtime = f.stat().st_mtime
            except Exception:
                n_bad += 1
                continue
            if not isinstance(d, dict) or "sessionId" not in d:
                continue
            clis = {c for c in (d.get("cliSessionId"), d.get("lastAssistantCliSessionId")) if isinstance(c, str) and c}
            if isinstance(d.get("worktreePath"), str) and d["worktreePath"].startswith("/"):
                APP_WORKTREES.add(norm(d["worktreePath"]))
            known_cli.update(clis or {""})
            if d.get("isArchived"):
                n_arch += 1
                archived_cli.update(clis)
                continue
            n_open += 1
            folders = {real(v) for k in ("cwd", "worktreePath", "originCwd")
                       if isinstance(v := d.get(k), str) and v.startswith("/")}
            open_chats.append((clis, folders, record_last_use(d, mtime, now)))
    # transcripts: chats the app does not know, or does not say are archived
    app_known = CLAUDE_APP.exists() and (n_open + n_arch) > 0 and n_bad == 0
    # without app records nothing says a chat is finished, so every transcript protects its folders
    cutoff = now - cfg_int(ctx, "chat_days") * 86400 if app_known else 0
    n_tx = 0
    cache = load_tx_cache()
    seen: dict[str, list] = {}
    tx_by_chat: dict[str, set] = {}   # chat id -> folders its recent transcripts name
    tx_last: dict[str, float] = {}    # chat id -> newest transcript write
    if CLAUDE_PROJECTS.exists():
        for proj in CLAUDE_PROJECTS.iterdir():
            if not proj.is_dir():
                continue
            for t in list(proj.glob("*.jsonl")) + list(proj.glob("*/subagents/*.jsonl")):
                chat_id = t.stem if t.parent == proj else t.parent.parent.name
                try:
                    st = t.stat()
                    tx_last[chat_id] = max(tx_last.get(chat_id, 0.0), st.st_mtime)
                    if st.st_mtime < cutoff or chat_id in archived_cli:
                        continue
                    entry = tx_folders(t, st, cache.get(str(t)))
                except OSError:
                    continue
                seen[str(t)] = entry
                n_tx += 1
                tx_by_chat.setdefault(chat_id, set()).update(real_once(v) for v in entry[5])
    save_tx_cache(seen)
    # An open chat unused for open_chat_idle_days stops protecting its folders, and so do its transcripts.
    # Only with every app record readable; a program still running in a folder protects it regardless (lsof).
    idle_days = cfg_int(ctx, "open_chat_idle_days")
    idle_cli: set[str] = set()
    n_idle = 0
    for clis, folders, last in open_chats:
        last = max([last] + [tx_last.get(c, 0.0) for c in clis])
        if app_known and idle_days > 0 and clis and now - last > idle_days * 86400:
            idle_cli.update(clis)
            n_idle += 1
        else:
            open_paths.update(folders)
            used(folders, last)
    for chat_id, folders in tx_by_chat.items():
        if chat_id not in idle_cli:
            open_paths.update(folders)
            used(folders, tx_last.get(chat_id, now))
    note = (f"{n_open} open ({n_idle} unused for {idle_days}+ days, so not protecting) and {n_arch} archived chats"
            f" in the Claude app, {n_tx} transcripts"
            if app_known else f"Claude app records missing or unreadable ({n_bad}); all {n_tx} transcripts protect their folders")
    return open_paths, note


def record_last_use(d: dict, mtime: float, now: float) -> float:
    """Last use of an app chat: its record's lastActivityAt (epoch ms) or the record file's time, whichever
    is newer. A missing, non-numeric or implausible value (before 2024 or in the future) counts as now."""
    v = d.get("lastActivityAt")
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return now
    secs = v / 1000.0
    if not (1704067200 <= secs <= now + 86400):  # 1 Jan 2024 .. tomorrow; a seconds value lands before 2024
        return now
    return max(secs, mtime)


class InUsePaths(set):
    def __init__(self, paths=(), mount_roots=()):
        super().__init__(paths)
        self.mount_roots = set(mount_roots)


def path_busy(path: str, busy) -> bool:
    pn = norm(path)
    return (any(inside(p, pn) for p in busy)
            or any(inside(pn, mount) for mount in getattr(busy, "mount_roots", ())))


def in_use_paths() -> set[str]:
    """Normalised paths a running program has open, or a running container mounts or was started from."""
    r = run(["lsof", "-n", "-P", "-Fn"], timeout=600, env={**os.environ, "LC_ALL": "en_US.UTF-8"})
    paths = {l[1:] for l in r.stdout.splitlines() if l.startswith("n/")}
    if r.returncode != 0 or r.stderr.strip() or len(paths) < 10:
        raise RuntimeError("could not list open files (lsof), so nothing can be judged unused; stopped this step")
    mount_roots = set()
    if have("docker") and run(["docker", "info"], timeout=20).returncode == 0:
        listing = run(["docker", "ps", "-q"], timeout=60)
        if listing.returncode:
            raise RuntimeError("could not list running containers; stopped this step")
        ids = listing.stdout.split()
        if ids:
            ins = run(["docker", "inspect", *ids], timeout=120)
            if ins.returncode != 0:
                raise RuntimeError("could not read running containers' mounts; stopped this step")
            for c in json.loads(ins.stdout or "[]"):
                for m in c.get("Mounts") or []:
                    if m.get("Source"):
                        paths.add(m["Source"])
                        mount_roots.add(norm(m["Source"]))
                wd = ((c.get("Config") or {}).get("Labels") or {}).get("com.docker.compose.project.working_dir")
                if wd:
                    paths.add(wd)
    return InUsePaths({norm(p) if p.startswith("/") else p for p in paths}, mount_roots)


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
    r = git("rev-parse", "--absolute-git-dir", cwd=wt)
    out = r.stdout.strip()
    return real(out) if r.returncode == 0 and out else ""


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


def submodule_data(wt: str) -> str | None:
    """Why this worktree may hold submodule data (keep it), or None if it holds none.
    A .gitmodules file alone is not data: most checkouts of a repo with submodules never initialise them.
    Paths come from the index (gitlinks, mode 160000) and .gitmodules; any doubt keeps the worktree."""
    r = git("rev-parse", "--git-path", "modules", cwd=wt)
    if r.returncode or not r.stdout.strip():
        return "could not check its submodules"
    modules = os.path.join(wt, r.stdout.strip())
    try:
        if os.path.lexists(modules) and (not os.path.isdir(modules) or os.path.islink(modules) or os.listdir(modules)):
            return "has initialised submodules (their history lives inside this worktree's git data)"
    except OSError:
        return "could not check its submodules"
    paths = set()
    ls = git("ls-files", "-s", "-z", cwd=wt)
    if ls.returncode:
        return "could not check its submodules"
    for entry in filter(None, ls.stdout.split("\0")):
        meta, _, path = entry.partition("\t")
        if meta.startswith("160000 "):
            paths.add(path)
    if os.path.lexists(os.path.join(wt, ".gitmodules")):
        c = git("config", "-z", "-f", ".gitmodules", "--get-regexp", r"^submodule\..*\.path$", cwd=wt)
        if c.returncode not in (0, 1):  # 1 = no such entries
            return "could not read .gitmodules"
        for entry in filter(None, c.stdout.split("\0")):
            _, _, path = entry.partition("\n")
            if path:
                paths.add(path)
    for p in sorted(paths):
        full = os.path.join(wt, p)
        try:
            if os.path.lexists(full) and (os.path.islink(full) or not os.path.isdir(full) or os.listdir(full)):
                return f"a submodule folder holds files ({p})"
        except OSError:
            return "could not check its submodules"
    return None


def regen_names(ctx: Ctx) -> frozenset:
    raw = ctx.cfg.get("paths", "regenerable", fallback="")
    return frozenset(l.strip() for l in raw.splitlines() if l.strip() and not l.strip().startswith("#") and "/" not in l)


def regenerable_dir(wt: str, rel: str, names) -> bool:
    """An ignored, real directory with an exact reinstallable name. node_modules must carry a package
    manager's marker and no unsaved pnpm patch work, whose edits exist only inside node_modules."""
    if not rel.endswith("/"):
        return False  # a file or a symlink (git lists a symlinked folder without the slash)
    full = os.path.join(wt, rel)
    name = os.path.basename(rel.rstrip("/"))
    if name not in names or os.path.islink(full) or not os.path.isdir(full):
        return False
    if name == "node_modules":
        has_marker = any(os.path.isfile(os.path.join(full, m)) for m in (".modules.yaml", ".package-lock.json"))
        return has_marker and not os.path.lexists(os.path.join(full, ".pnpm_patches"))
    return True


def ignored_keep_list(wt: str, cap_k: int, regen=()):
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
        # Every ignored folder is searched for a repository hiding inside it, reinstallable ones included.
        if is_dir:
            for base, dirs, files in os.walk(full, followlinks=False):
                if ".git" in dirs or ".git" in files:
                    return None, -2
        # Only exact reinstallable names with their markers (regenerable in settings) skip the archive;
        # everything else ignored is preserved byte for byte.
        if regenerable_dir(wt, rel, regen):
            continue
        k = du_k(full) if os.path.isdir(full) else (os.lstat(full).st_size // 1024 if os.path.lexists(full) else 0)
        total += k
        keep.append(rel.rstrip("/"))
        if total > cap_k:
            return None, total
    return keep, total


def nested_mount(path: str) -> bool:
    result = run(["mount"], timeout=30)
    if result.returncode or not result.stdout.strip():
        raise RuntimeError("could not inspect mounted filesystems")
    target = norm(path)
    for line in result.stdout.splitlines():
        match = re.search(r" on (.+) \(", line)
        if not match:
            raise RuntimeError("could not parse mounted filesystems")
        if inside(norm(match.group(1)), target):
            return True
    return False


def tag_file(wt: str) -> Path:
    return FINISHED_TAGS / (hashlib.sha256(real(wt).encode()).hexdigest()[:16] + ".json")


def finished_tag(ctx: Ctx, wt: str, gd: str):
    """The finished-chat tag that still fits this worktree, as (tag, ""), else (None, why it does not count).
    A tag fits while the folder is on the branch and commit it names and nothing in it was touched since."""
    if cfg_int(ctx, "finished_grace_minutes") <= 0:
        return None, ""
    try:
        tag = json.loads(tag_file(wt).read_text())
    except FileNotFoundError:
        return None, ""
    except (OSError, ValueError):
        return None, "its finished tag cannot be read"
    at = tag.get("tagged_at") if isinstance(tag, dict) else None
    if (not isinstance(tag, dict) or tag.get("version") != 1 or not isinstance(tag.get("allow"), list)
            or isinstance(at, bool) or not isinstance(at, (int, float)) or at > time.time() + 60):
        return None, "its finished tag is not one this app understands"
    if real(str(tag.get("folder", ""))) != real(wt):
        return None, "its finished tag names another folder"
    head = git("rev-parse", "--verify", "-q", "HEAD", cwd=wt).stdout.strip()
    branch = git("symbolic-ref", "-q", "--short", "HEAD", cwd=wt).stdout.strip()
    if not head or tag.get("head") != head or (tag.get("branch") or "") != branch:
        return None, "its finished tag is out of date (the branch or commit changed since)"
    trimmed = tag.get("trimmed_at")
    touched = max(at, trimmed if isinstance(trimmed, (int, float)) and not isinstance(trimmed, bool) else 0)
    if last_activity(wt, gd) > touched + 120:
        return None, "its finished tag is out of date (the folder was used since)"
    # Edits deep in the tree move no time the check above reads; git's own account of the folder does. A tag
    # written when that account could not be read carries none and is not trusted.
    st = git("status", "--porcelain", "--untracked-files=all", cwd=wt)
    if not tag.get("status") or st.returncode != 0 or hashlib.sha256(st.stdout.encode()).hexdigest() != tag["status"]:
        return None, "its finished tag is out of date (files changed since)"
    return tag, ""


def chat_since_tag(wn: str, chat_paths, tag) -> bool:
    """Whether a chat that names this folder (or one inside it) has been used since the tag was written.
    A chat with no known last use counts as used."""
    limit = (tag["tagged_at"] + TAG_TAIL_S) if tag else float("-inf")
    return any(CHAT_LAST_USE.get(p, float("inf")) > limit for p in chat_paths if inside(p, wn))


def landed_in_default(wt: str, head: str) -> bool:
    """Whether merging this commit into the server's main branch, as last fetched, would change nothing:
    everything its commits hold is already there. That is how a branch looks after it landed by squash."""
    named = git("symbolic-ref", "--short", "-q", "refs/remotes/origin/HEAD", cwd=wt)
    names = [named.stdout.strip()] if named.returncode == 0 and named.stdout.strip().startswith("origin/") else []
    for name in names + ["origin/main", "origin/master"]:
        if git("rev-parse", "-q", "--verify", f"refs/remotes/{name}^{{commit}}", cwd=wt).returncode == 0:
            merged = git("merge-tree", "--write-tree", name, head, cwd=wt)
            tree = git("rev-parse", "-q", "--verify", f"{name}^{{tree}}", cwd=wt).stdout.strip()
            return merged.returncode == 0 and bool(tree) and merged.stdout.splitlines()[:1] == [tree]
    return False


def holds_repository(full: str) -> bool:
    for base, dirs, files in os.walk(full, followlinks=False):
        if ".git" in dirs or ".git" in files:
            return True
    return False


def trim_list(ctx: Ctx, wt: str):
    """Reinstallable ignored folders in a worktree as [(relative path, kB)]; None if they cannot be listed
    or a repository sits inside one of them."""
    names = regen_names(ctx)
    r = git("ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--directory", cwd=wt)
    if r.returncode != 0:
        return None
    found = []
    for rel in filter(None, r.stdout.split("\0")):
        if not regenerable_dir(wt, rel, names):
            continue
        full = os.path.join(wt, rel)
        if holds_repository(full):
            return None
        found.append((rel.rstrip("/"), du_k(full)))
    return found


def judge(ctx: Ctx, main: str, e: dict, protect_globs, never, chat_paths, open_files, clean_also=(), mark=None):
    """Returns (verdict, reason, info). verdict: remove | keep. `mark`, when given, receives the finished-chat
    tag that fits the worktree and whether the worktree passed every rule that protects a folder in use."""
    wt = real(e["path"])
    if e["prunable"] or not os.path.isdir(wt):
        return "keep", "folder already gone (git worktree prune tidies it)", {}
    if path_protected(ctx, Path(wt)) or under(wt, never) or any(inside(norm(p), norm(wt)) for p in never):
        return "keep", "under a 'never' path", {}
    if (matches(wt, protect_globs) or matches(e["path"], protect_globs)
            or any(inside(norm(p), norm(wt)) for pattern in protect_globs for p in glob.glob(pattern))):
        return "keep", "protected in config", {}
    wn = norm(wt)
    claude_made = ("/.claude/worktrees/" in wn or wn in APP_WORKTREES
                   or (e["locked"] is not None and LOCK_RE.match(e["locked"].strip()) is not None))
    if not claude_made and not matches(wt, clean_also):
        return "keep", "not made by Claude (add it to clean_also in settings to include it)", {}
    gd = git_dir(wt)
    tag, tag_note = finished_tag(ctx, wt, gd) if gd and os.path.isdir(gd) else (None, "")
    if mark is not None:
        mark.update(tag=tag, tag_note=tag_note)  # the report names every tagged folder, whatever keeps it
    # A chat that tagged its folder as finished stops protecting it by its record, but only while every chat
    # naming the folder has been silent since the tag. A running program always protects it.
    chat_here = any(inside(p, wn) for p in chat_paths)
    if chat_here and chat_since_tag(wn, chat_paths, tag):
        return "keep", "a Claude chat works in it", {}
    if path_busy(wt, open_files):
        return "keep", "a running program or container is using it", {}
    stale_lock = False
    if e["locked"] is not None:
        alive = lock_owner_alive(e["locked"])
        if alive is None:
            return "keep", f"locked ({e['locked'] or 'no reason given'})", {}
        if alive:
            return "keep", "its chat is still open (helper-agent lock)", {}
        stale_lock = True
    if nested_mount(wt):
        return "keep", "contains a mounted filesystem", {}
    if not gd or not os.path.isdir(gd):
        return "keep", "cannot read its git data", {}
    for f in IN_PROGRESS:
        if os.path.exists(os.path.join(gd, f)):
            return "keep", f"a {f.lower().replace('_', ' ')} is in progress", {}
    if mark is not None:
        mark.update(tag=tag, gd=gd, past_guards=True)
    if chat_here and not (tag and "remove" in tag["allow"]):
        return "keep", "a Claude chat works in it", {}  # a tag that only allows trimming never frees the folder
    sub = submodule_data(wt)
    if sub:
        return "keep", sub, {}
    if os.path.exists(os.path.join(gd, "info/sparse-checkout")) and \
            git("config", "--bool", "core.sparseCheckout", cwd=wt).stdout.strip() == "true":
        return "keep", "sparse checkout", {}
    flags_result = git("ls-files", "-v", cwd=wt)
    if flags_result.returncode:
        return "keep", "could not inspect tracked-file flags", {}
    flags = flags_result.stdout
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
    may_go = tag is not None and "remove" in tag["allow"]
    landed = False
    if not on_remote:
        landed = may_go and tag.get("work") == "landed" and landed_in_default(wt, head)
        if not landed:
            return "keep", "has commits that are on no remote", {}
    own_refs = git("for-each-ref", "--format=%(refname)", "refs/worktree", "refs/bisect", cwd=wt).stdout.strip()
    if own_refs:
        return "keep", "has refs of its own (refs/worktree or bisect)", {}
    lost = reflog_only_commits(wt, gd)
    if lost is None:
        return "keep", "too many commits only its history log remembers", {}
    need_h = cfg_int(ctx, "idle_hours")
    if may_go:
        grace = cfg_int(ctx, "finished_grace_minutes")
        if (time.time() - tag["tagged_at"]) / 60 < grace:
            return "keep", f"its chat finished less than {grace} minutes ago", {}
        need_h = grace / 60
    idle_h = (time.time() - last_activity(wt, gd)) / 3600
    if idle_h < need_h:
        return "keep", f"used {idle_h:.0f}h ago", {}
    cap_k = cfg_int(ctx, "ignored_backup_mb") * 1024
    keep_files, total_k = ignored_keep_list(wt, cap_k, regen_names(ctx))
    if keep_files is None:
        why = {-1: "could not list its ignored files", -2: "a git repository sits inside its ignored files"}.get(
            total_k, f"over {cap_k // 1024} MB of ignored files requiring preservation")
        return "keep", why, {}
    where = "its work is already in main" if landed else "all commits on a remote"
    why = f"its chat finished and tagged it; clean, {where}" if may_go else f"clean, {where}, idle {idle_h / 24:.0f}d"
    return "remove", why, {
        "head": head, "gd": gd, "stale_lock": stale_lock, "keep_files": keep_files, "lock": e["locked"], "lost": lost,
        "idle_hours": need_h, "tagged": may_go}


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
    if nested_mount(wt) or path_protected(ctx, Path(wt)):
        return "mounted filesystem or protected path"
    wn = norm(wt)
    tagged = bool(info.get("tagged"))
    tag = finished_tag(ctx, wt, gd)[0] if tagged else None
    if tagged and not (tag and "remove" in tag["allow"]):
        return "its finished tag no longer fits it"
    if chat_since_tag(wn, chat_paths, tag):
        return "a chat started using it"
    if path_busy(wt, open_files):
        return "a program started using it"
    # re-check right before removing: another chat may have started using it since the scan
    status = git("status", "--porcelain=v1", cwd=wt)
    if status.returncode:
        return "git status failed since the scan"
    if status.stdout.strip():
        return "changed since the scan"
    if git("rev-parse", "HEAD", cwd=wt).stdout.strip() != info["head"]:
        return "moved since the scan"
    if (time.time() - last_activity(wt, gd)) / 3600 < info.get("idle_hours", cfg_int(ctx, "idle_hours")):
        return "used since the scan"
    lockf = os.path.join(gd, "locked")
    now_lock = Path(lockf).read_text().strip() if os.path.exists(lockf) else None
    was_lock = info["lock"].strip() if info["lock"] is not None else None
    if now_lock != was_lock:
        return "lock changed since the scan"
    keep_files, _ = ignored_keep_list(wt, cfg_int(ctx, "ignored_backup_mb") * 1024, regen_names(ctx))
    if keep_files is None:
        return "its ignored files changed since the scan"
    info["keep_files"] = keep_files
    lost = reflog_only_commits(wt, gd)
    if lost is None:
        return "could not check its history log"
    def ignored_snapshot():
        rows = []
        for rel in keep_files:
            root = Path(wt, rel)
            paths = [root]
            if root.is_dir() and not root.is_symlink():
                for base, dirs, files in os.walk(root, followlinks=False):
                    paths.extend(Path(base, name) for name in dirs + files)
            for path in paths:
                rows.append((str(path), file_identity(path.lstat())))
        return sorted(rows)
    ignored_before = ignored_snapshot()
    name = backup_name(main, wt) + "-" + ctx.run_id + "-" + uuid.uuid4().hex[:8]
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
            fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as raw:
                with tarfile.open(fileobj=raw, mode="w:gz") as tf:
                    for rel in info["keep_files"]:
                        tf.add(os.path.join(wt, rel), arcname=rel)
                raw.flush()
                os.fsync(raw.fileno())
            with tarfile.open(dest, "r:gz") as tf:
                names = tf.getnames()
                if any(rel not in names for rel in info["keep_files"]):
                    return "ignored-file archive verification failed"
                for member in tf:
                    if member.isfile():
                        f = tf.extractfile(member)
                        while f.read(1024*1024):
                            pass
        except Exception as ex:
            return f"could not back up ignored files ({ex})"
    # Backup may take time. Refresh activity and status after it, immediately before removal.
    if nested_mount(wt):
        return "mounted filesystem appeared during backup"
    fresh_chats, _ = chat_folders(ctx)
    fresh_open = in_use_paths()
    tag = finished_tag(ctx, wt, gd)[0] if tagged else None
    if tagged and not tag:
        return "its finished tag stopped fitting it during backup"
    if chat_since_tag(wn, {norm(p) for p in fresh_chats}, tag) or path_busy(wt, fresh_open):
        return "a chat or program started using it during backup"
    current_keep, _ = ignored_keep_list(wt, cfg_int(ctx, "ignored_backup_mb") * 1024, regen_names(ctx))
    if current_keep != keep_files or ignored_snapshot() != ignored_before:
        return "ignored content changed during backup"
    status = git("status", "--porcelain=v1", cwd=wt)
    if status.returncode or status.stdout.strip() or git("rev-parse", "HEAD", cwd=wt).stdout.strip() != info["head"]:
        return "status or HEAD changed during backup"
    sub = submodule_data(wt)  # `git worktree remove --force` would delete submodules set up since the scan
    if sub:
        return f"{sub} (since the scan)"
    if info["stale_lock"]:
        if git("worktree", "unlock", wt, cwd=main).returncode:
            return "could not release stale lock"
    ctx.record(wt, "intent", operation="retire-worktree", backup_ref=ref)
    CRITICAL[0] = True  # a stop request waits until git has finished removing this one
    try:
        r = git("worktree", "remove", "--force", wt, cwd=main)
    finally:
        CRITICAL[0] = False
    if r.returncode != 0:
        ctx.fail(wt, "git worktree removal failed; inspect possible partial cleanup")
        partial = " (partly removed)" if not os.path.isdir(os.path.join(wt, ".git")) and os.path.isdir(wt) else ""
        return (r.stderr.strip().splitlines() or ["git refused"])[-1] + partial
    ctx.record(wt, "removed", operation="retire-worktree", backup_ref=ref)
    try:
        tag_file(wt).unlink()
    except OSError:
        pass
    if STOP[0]:
        raise SystemExit(130)
    return None


HOLDS_WORK = re.compile(r"uncommitted or untracked files$|^has commits that are on no remote$")


def held_work_sizes(paths) -> dict:
    """KiB per kept worktree. du on a worktree is slow, so a size measured within a day is reused; the ones
    to measure go to one du call, so files they share (hard links) are counted once."""
    f = STATE / "held-work-sizes.json"
    try:
        known = json.loads(f.read_text())
        known = known if isinstance(known, dict) else {}
    except Exception:
        known = {}
    now, out, todo = time.time(), {}, []
    for p in paths:
        e = known.get(p)
        if isinstance(e, list) and len(e) == 2 and all(isinstance(x, (int, float)) for x in e) and 0 <= now - e[1] < 86400:
            out[p] = [int(e[0]), e[1]]
        else:
            todo.append(p)
    if todo:
        r = run(["du", "-sk", *todo], timeout=1800)
        got = {l.split("\t", 1)[1]: int(l.split("\t", 1)[0]) for l in r.stdout.splitlines()
               if "\t" in l and l.split("\t", 1)[0].isdigit()}
        for p in todo:
            out[p] = [got.get(p, 0), now]
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        tmp = f.with_suffix(".tmp")
        tmp.write_text(json.dumps(out))
        os.replace(tmp, f)
    except OSError:
        pass
    return {p: v[0] for p, v in out.items()}


def report_held_work(ctx: Ctx, kept: dict):
    """Worktrees kept because their work is on no remote, listed with sizes on every run. Nothing removes
    them, so they are what can grow unnoticed; past the limit a scheduled run sends a notification."""
    held = sorted({real(p): why for why, ps in kept.items() if HOLDS_WORK.search(why) for p in ps}.items())
    limit = ctx.cfg.getfloat("alerts", "unpushed_work_gb", fallback=20.0)
    if not held:
        ctx.held_work = (0, 0.0, limit)
        return
    sizes = held_work_sizes([p for p, _ in held])
    total = sum(sizes.values()) * 1024 / 1e9
    ctx.held_work = (len(held), total, limit)
    over = limit > 0 and total > limit
    say(f"holding work that is on no remote (never removed): {len(held)} worktrees, {total:.1f} GB"
        + (f"; ABOVE your {limit:g} GB alert" if over else f" (alert above {limit:g} GB)" if limit > 0 else ""))
    for p, why in sorted(held, key=lambda x: -sizes.get(x[0], 0))[:15]:
        say(f"  {sizes.get(p, 0) * 1024 / 1e9:>6.1f} GB  {tilde(p)}  ({why})")
    if len(held) > 15:
        say(f"  ... and {len(held) - 15} more")


def step_worktrees(ctx: Ctx):
    step("Worktrees: clean, every commit on a remote, unused, and no chat or program using them")
    chat_raw, note = chat_folders(ctx)
    chat_paths = {norm(p) for p in chat_raw}
    say(note)
    protect = cfg_paths(ctx, "protect")
    never = [real(p) for pattern in cfg_paths(ctx, "never") for p in (glob.glob(pattern) or [pattern])]
    open_files = in_use_paths()
    repos = discover_repos(ctx, chat_raw)
    say(f"{len(repos)} repositories: " + ", ".join(tilde(m) for m in sorted(repos.values())))
    plan, kept = [], {}
    trims, tagged_kept, stale_tags = [], [], []
    for common, main in sorted(repos.items(), key=lambda kv: kv[1]):
        for e in worktrees(main):
            mark = {}
            v, why, info = judge(ctx, main, e, protect, never, chat_paths, open_files, cfg_paths(ctx, "clean_also"), mark)
            if v == "remove":
                plan.append((main, real(e["path"]), why, info))
                continue
            kept.setdefault(why if not why.startswith("used ") else "used in the last day", []).append(e["path"])
            if mark.get("tag_note"):
                stale_tags.append((e["path"], mark["tag_note"]))
            tag = mark.get("tag")
            if tag:
                tagged_kept.append((e["path"], why))
                # A finished chat's folder that must stay still gives back what can be reinstalled, once
                # the tag has stood as long as a removal would wait.
                waited = (time.time() - tag["tagged_at"]) / 60 >= cfg_int(ctx, "finished_grace_minutes")
                if mark.get("past_guards") and "trim" in tag["allow"] and waited:
                    items = trim_list(ctx, real(e["path"]))
                    if items:
                        trims.append((real(e["path"]), mark["gd"], items))
    sizes = {wt: du_k(wt) for _, wt, _, _ in plan}
    say(f"to remove: {len(plan)} worktrees, {gb(sum(sizes.values()))}")
    for main, wt, why, info in plan:
        extra = f"; saves {len(info['keep_files'])} ignored files" if info["keep_files"] else ""
        extra += "; its chat has closed" if info["stale_lock"] else ""
        extra += f"; backs up {len(info['lost'])} commits only its history had" if info["lost"] else ""
        say(f"  {gb(sizes[wt]):>8}  {tilde(wt)}  ({why}{extra})")
    say("kept: " + "; ".join(f"{len(v)} {k}" for k, v in sorted(kept.items(), key=lambda kv: -len(kv[1]))))
    if tagged_kept or trims or stale_tags:
        say(f"finished chats (tagged by the finish-chat clean-up): {len(tagged_kept)} folders kept for now")
        for path, why in tagged_kept:
            say(f"            {tilde(path)}  ({why})")
        trim_k = sum(k for _, _, items in trims for _, k in items)
        say(f"   to trim in them: {sum(len(i) for _, _, i in trims)} reinstallable folders in {len(trims)} worktrees, {gb(trim_k)}")
        for wt, _, items in trims:
            say(f"  {gb(sum(k for _, k in items)):>8}  {tilde(wt)}  ({', '.join(rel for rel, _ in items[:4])}"
                + (f" and {len(items) - 4} more" if len(items) > 4 else "") + ")")
        for path, note in stale_tags:
            say(f"   tag ignored: {tilde(path)}  ({note})")
    report_held_work(ctx, kept)
    if not ctx.apply:
        return
    fingerprint = rules_fingerprint(ctx)
    if ctx.scheduled:
        cap = cfg_int(ctx, "scheduled_max_worktrees")
        if confirmed_rules() != fingerprint:
            say("scheduled run removes no worktrees: the rules or settings changed since the last Clean up you "
                "started yourself. Run Clean up now once to confirm them.")
            return
        if len(plan) > cap:
            say(f"scheduled run removes no worktrees: {len(plan)} qualify, more than scheduled_max_worktrees ({cap}). "
                "Check the list above and run Clean up now yourself.")
            return
    done = 0
    # fresh look just before removing: chats and programs may have moved in since the scan
    chat_raw, _ = chat_folders(ctx)
    chat_paths = {norm(p) for p in chat_raw}
    open_files = in_use_paths()
    for main, wt, why, info in plan:
        if STOP[0]:
            raise SystemExit(130)
        chat_raw, _ = chat_folders(ctx)
        chat_paths = {norm(p) for p in chat_raw}
        open_files = in_use_paths()
        err = remove_worktree(ctx, main, wt, info, chat_paths, open_files)
        if err:
            say(f"  kept {tilde(wt)}: {err}")
        else:
            done += 1
            ctx.removed_k += sizes[wt]
            ctx.worktrees_removed.append(os.path.basename(wt))
    say(f"removed {done}; backup refs under refs/backup/disk-cleanup/{ctx.today}/ in each repository")
    trimmed = trim_finished(ctx, trims)
    if trims:
        say(f"trimmed {trimmed} reinstallable folders in finished chats' worktrees")
    forget_orphan_tags()
    if not ctx.scheduled:
        save_confirmed_rules(fingerprint)  # a Clean up you started confirms these rules for scheduled runs


def trim_finished(ctx: Ctx, trims) -> int:
    """Remove reinstallable folders from tagged worktrees that are kept. Everything is checked again first."""
    done = 0
    names = regen_names(ctx)
    for wt, gd, items in trims:
        if STOP[0]:
            raise SystemExit(130)
        tag, _ = finished_tag(ctx, wt, gd)
        if not tag or "trim" not in tag["allow"]:
            say(f"  not trimmed {tilde(wt)}: its finished tag no longer fits it")
            continue
        chats = {norm(p) for p in chat_folders(ctx)[0]}
        if (nested_mount(wt) or path_protected(ctx, Path(wt)) or path_busy(wt, in_use_paths())
                or chat_since_tag(norm(wt), chats, tag)):
            say(f"  not trimmed {tilde(wt)}: a chat or program started using it, or it is protected")
            continue
        for rel, k in items:
            full = os.path.join(wt, rel)
            # the folder itself, where git listed it: not something a link now points to from that place
            if real(full) != os.path.join(real(wt), rel) or not regenerable_dir(wt, rel + "/", names) or holds_repository(full):
                continue
            ctx.record(full, "intent", operation="trim-finished")
            try:
                shutil.rmtree(full)
            except OSError as ex:
                ctx.fail(full, f"could not remove a reinstallable folder ({ex})")
                continue
            ctx.record(full, "removed", operation="trim-finished")
            ctx.removed_k += k
            done += 1
        # Removing a folder changes its parent's time; note the trim so the tag still fits afterwards.
        try:
            tag["trimmed_at"] = time.time()
            tmp = tag_file(wt).with_suffix(".tmp")
            tmp.write_text(json.dumps(tag, indent=1) + "\n")
            os.replace(tmp, tag_file(wt))
        except OSError:
            pass
    return done


def forget_orphan_tags():
    """Drop tags whose folder is gone: the app archived the chat, or this app removed the worktree."""
    try:
        files = list(FINISHED_TAGS.glob("*.json"))
    except OSError:
        return
    for f in files:
        try:
            folder = json.loads(f.read_text()).get("folder")
        except (OSError, ValueError, AttributeError):
            continue
        if isinstance(folder, str) and folder.startswith("/") and not os.path.lexists(folder):
            try:
                f.unlink()
            except OSError:
                pass


RULES_VERSION = "4"  # bump when the worktree rules change, so scheduled runs wait for a confirmed Clean up


def rules_fingerprint(ctx: Ctx) -> str:
    parts = {s: dict(ctx.cfg.items(s)) for s in ("limits", "paths") if ctx.cfg.has_section(s)}
    return hashlib.sha256(json.dumps([RULES_VERSION, parts], sort_keys=True).encode()).hexdigest()


def confirmed_rules() -> str:
    try:
        return json.loads((STATE / "confirmed-rules.json").read_text()).get("fingerprint", "")
    except (OSError, ValueError, AttributeError):
        return ""


def save_confirmed_rules(fingerprint: str):
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        tmp = STATE / "confirmed-rules.json.tmp"
        tmp.write_text(json.dumps({"fingerprint": fingerprint, "at": dt.datetime.now().isoformat(timespec="seconds")}))
        os.replace(tmp, STATE / "confirmed-rules.json")
    except OSError:
        pass


# ----------------------------------------------------------------------------- docker
def step_docker(ctx: Ctx):
    step("Docker (report only)")
    say("All containers, images, build cache and volumes are retained; use a reviewed Docker inventory separately.")


# ----------------------------------------------------------------------------- agent runs
def step_runs(ctx: Ctx):
    step("Agent run workspaces (report only)")
    say("Retained: finished/old does not establish disposable output or verified handoff.")


# ----------------------------------------------------------------------------- your own commands
def run_group(cmd: str, timeout=1800) -> subprocess.CompletedProcess:
    """A configured command in its own process group, so a stop or timeout ends everything it started,
    not just the shell."""
    p = subprocess.Popen(["/bin/sh", "-c", cmd], cwd=str(HOME), stdin=subprocess.DEVNULL,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True)
    try:
        out, _ = p.communicate(timeout=timeout)
        return subprocess.CompletedProcess(cmd, p.returncode, out, "")
    except BaseException:
        try:
            os.killpg(p.pid, signal.SIGTERM)
            p.wait(timeout=20)
        except (ProcessLookupError, subprocess.TimeoutExpired):
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        raise


def step_commands(ctx: Ctx):
    def listed(key):
        raw = ctx.cfg.get("commands", key, fallback="")
        return [l.strip() for l in raw.splitlines() if l.strip() and not l.strip().startswith("#")]
    key = "after_clean" if ctx.apply else "after_preview"
    # The daily scheduled clean-up, which nobody watches, runs only the commands listed for it.
    unwatched = ctx.scheduled and not ctx.cfg.getboolean("commands", "run_when_scheduled", fallback=False)
    if unwatched and ctx.apply and listed("after_scheduled"):
        key = "after_scheduled"
        unwatched = False
    cmds = listed(key)
    if not cmds:
        return
    step(f"Your own commands ({key} in settings)")
    if unwatched:
        say("skipped: a scheduled run does not run your commands unless run_when_scheduled = yes in [commands] "
            "(or they are listed under after_scheduled)")
        return
    for c in cmds:
        if STOP[0]:
            raise SystemExit(130)
        say(f"$ {c}")
        try:
            r = run_group(c)
        except subprocess.TimeoutExpired:
            ctx.fail(c, "command timed out after 30 min; it and everything it started were stopped")
            continue
        for l in (r.stdout or "").strip().splitlines()[-20:]:
            say("  " + l[:150])
        if r.returncode:
            ctx.fail(c, f"hook exited {r.returncode}")


# ----------------------------------------------------------------------------- report
def step_report(ctx: Ctx):
    step("For you to decide (never removed)")
    paths = [HOME / ".codex/sessions", HOME / ".codex/thread_history_1.sqlite",
             HOME / ".codex/generated_images", HOME / ".codex/worktrees", HOME / ".codex/cache",
             HOME / ".claude/projects", HOME / "Documents/ChatGPT", HOME / ".colima", HOME / "Library/Containers/com.docker.docker",
             HOME / ".gradle", HOME / "Library/Developer/CoreSimulator"] + [Path(p) for p in cfg_paths(ctx, "report")]
    # these are only reported, so a size measured within a day is good enough (du on them is slow)
    f = STATE / "report-sizes.json"
    try:
        known = json.loads(f.read_text())
        known = known if isinstance(known, dict) else {}
    except Exception:
        known = {}
    now, rows, keep = time.time(), [], {}
    current_free = free_k()
    has_baseline = "_free_k" in known
    previous_free = known.pop("_free_k", current_free)
    refresh = ctx.options.refresh_report or not isinstance(previous_free, (int, float)) or previous_free - current_free > 10*1024*1024
    for p in dict.fromkeys(paths):
        if not os.path.exists(p):
            continue
        e = known.get(str(p))
        if (not refresh and isinstance(e, list) and len(e) == 2 and all(isinstance(x, (int, float)) for x in e)
                and 0 <= now - e[1] < 86400):
            k, at = int(e[0]), e[1]
        else:
            k, at = du_k(p), now
        keep[str(p)] = [k, at]
        rows.append((k, p, at))
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        keep["_free_k"] = current_free if refresh or not has_baseline else previous_free
        f.with_suffix(".tmp").write_text(json.dumps(keep))
        os.replace(f.with_suffix(".tmp"), f)
    except OSError:
        pass
    for k, p, at in sorted(rows, key=lambda r: -r[0]):
        if k > 1048576:
            age = int((now - at) // 3600)
            say(f"{gb(k):>9}  {tilde(str(p))}" + (f"  (measured {age} h ago)" if age else ""))
    say("Folder allocations may share APFS blocks: do not sum nested/shared rows as physical reclaim estimates.")
    say("Chat history, generated artwork and databases are retained. Worktree retirement is separate.")
    say("Build-output candidates inside retained worktrees require an exact reviewed inventory and idle window.")
    generated = []
    for pattern in cfg_paths(ctx, "generated_outputs"):
        for raw in glob.glob(pattern):
            p = Path(raw)
            if not p.is_dir() or root_has_alias(p):
                continue
            if not any(inside(norm(str(p)), norm(str(parent))) for parent in generated):
                generated = [q for q in generated if not inside(norm(str(q)), norm(str(p)))]
                generated.append(p)
    for p in sorted(generated):
        marker = "Next.js products" if p.name == ".next" and ((p / "BUILD_ID").is_file() or (p / "cache").is_dir()) else "unverified generated-output candidate"
        say(f"{gb(du_k(p))} {tilde(str(p))} ({marker}; retained, included in parent folder totals)")


# ----------------------------------------------------------------------------- schedule
SCHED_LABEL = "local.disk-cleanup.scheduled"
LAUNCH_AGENTS = Path(os.environ.get("DC_LAUNCH_AGENTS", str(HOME / "Library/LaunchAgents")))
LAUNCHCTL = os.environ.get("DC_LAUNCHCTL", "launchctl")


def python3() -> str:
    """A Python that runs unattended. /usr/bin/python3 is Apple's stub, which exits until the Xcode licence is
    accepted, so it is the last choice (same order as the menu bar app)."""
    for p in ("/opt/homebrew/bin/python3", "/usr/local/bin/python3",
              "/Library/Developer/CommandLineTools/usr/bin/python3", "/usr/bin/python3"):
        if os.access(p, os.X_OK):
            return p
    return sys.executable


def sched_plist() -> Path:
    return LAUNCH_AGENTS / f"{SCHED_LABEL}.plist"


def parse_hhmm(value: str):
    m = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", value.strip())
    if not m:
        raise ValueError(f"time must be HH:MM (24-hour), got {value!r}")
    return int(m.group(1)), int(m.group(2))


def schedule_status() -> str:
    """'daily at HH:MM' or 'off'. The LaunchAgent file is the only record of the schedule."""
    import plistlib
    try:
        d = plistlib.loads(sched_plist().read_bytes())
        t = d["StartCalendarInterval"]
        return f"daily at {int(t['Hour']):02d}:{int(t['Minute']):02d}"
    except (OSError, KeyError, ValueError, TypeError, plistlib.InvalidFileException):
        return "off"


def set_schedule(value: str) -> int:
    """Install, change or remove the daily clean-up. launchd runs a time missed during sleep at wake."""
    import plistlib
    domain = f"gui/{os.getuid()}"
    run([LAUNCHCTL, "bootout", f"{domain}/{SCHED_LABEL}"], timeout=30)  # not loaded is fine
    if value.strip().lower() in {"off", "none", "no"}:
        try:
            sched_plist().unlink()
        except FileNotFoundError:
            pass
        print("Scheduled clean-up: off")
        return 0
    try:
        hour, minute = parse_hhmm(value)
    except ValueError as ex:
        print(ex, file=sys.stderr)
        return 2
    python = python3()
    LOGS.mkdir(parents=True, exist_ok=True)
    data = {
        "Label": SCHED_LABEL,
        # Python itself is the program launchd runs and signals, so a stop reaches its own handler (which
        # lets a worktree removal finish); it keeps the Mac awake with caffeinate -w <its pid>.
        "ProgramArguments": [python, str(Path(__file__).resolve()), "--apply", "--scheduled"],
        "ExitTimeOut": 300,
        "StartCalendarInterval": {"Hour": hour, "Minute": minute},
        "WorkingDirectory": str(HOME),
        "StandardOutPath": str(LOGS / "scheduled-launchd.log"),
        "StandardErrorPath": str(LOGS / "scheduled-launchd.log"),
        "ProcessType": "Background",
        "LowPriorityIO": True,
        "Nice": 10,
    }
    LAUNCH_AGENTS.mkdir(parents=True, exist_ok=True)
    tmp = sched_plist().with_suffix(".tmp")
    tmp.write_bytes(plistlib.dumps(data))
    os.replace(tmp, sched_plist())
    r = run([LAUNCHCTL, "bootstrap", domain, str(sched_plist())], timeout=30)
    if r.returncode:
        print(f"Wrote {sched_plist()} but launchctl could not load it: {r.stderr.strip()}", file=sys.stderr)
        return 1
    print(f"Scheduled clean-up: daily at {hour:02d}:{minute:02d} (a time missed while asleep runs at wake)")
    return 0


def on_battery() -> bool:
    if os.environ.get("DC_ASSUME_AC") == "1":  # tests
        return False
    r = run(["pmset", "-g", "batt"], timeout=10)
    return r.returncode == 0 and "'Battery Power'" in r.stdout


def notify(title: str, body: str):
    sink = os.environ.get("DC_NOTIFY_LOG")  # tests: what would have been shown
    if sink:
        with open(sink, "a") as f:
            f.write(f"{title}\t{body}\n")
    if os.environ.get("DC_NO_NOTIFY") == "1":  # tests
        return

    def esc(s):
        return s.replace("\\", "\\\\").replace('"', '\\"')
    run(["osascript", "-e", f'display notification "{esc(body)}" with title "{esc(title)}"'], timeout=15)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--schedule", metavar="HH:MM|off", help="Run Clean up every day at this time, or 'off'")
    parser.add_argument("--schedule-status", action="store_true", help="Print the daily schedule")
    parser.add_argument("--scheduled", action="store_true", help=argparse.SUPPRESS)  # set by the LaunchAgent
    for flag, help_text in [
        ("apply", "Apply verified cache cleanup"), ("init-config", "Initialize settings"),
        ("retire-worktrees", "Accepted for compatibility; Clean up retires eligible worktrees"),
        ("run-hooks", "Accepted for compatibility; configured commands run on every run"),
        ("idle-caches", "Reset verified Go/lint hash entries, including recent entries"),
        ("builds-paused", "Affirm build producers are coordinated and paused until cleanup completes"),
        ("refresh-report", "Refresh cached folder measurements")]:
        parser.add_argument("--" + flag, action="store_true", help=help_text)
    options = parser.parse_args()
    if options.idle_caches and not options.builds_paused:
        parser.error("--idle-caches requires --builds-paused after coordinating all build producers")
    apply = options.apply
    if options.init_config:
        load_config()
        print(CONFIG)
        return 0
    if options.schedule_status:
        print(schedule_status())
        return 0
    if options.schedule:
        return set_schedule(options.schedule)
    if options.scheduled and (not apply or options.idle_caches):
        parser.error("--scheduled is only for the daily LaunchAgent (normal --apply)")
    LOGS.mkdir(parents=True, exist_ok=True)
    STATE.mkdir(parents=True, exist_ok=True)
    if options.scheduled and on_battery():
        print(f"{dt.datetime.now():%Y-%m-%d %H:%M} scheduled clean-up skipped: on battery power")
        notify("Scheduled disk clean-up skipped", "The Mac was on battery power. It runs again tomorrow.")
        return 0
    lockf = open(STATE / "run.lock", "w")
    try:
        fcntl.flock(lockf, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("Another clean-up is already running.", file=sys.stderr)
        if options.scheduled:
            notify("Scheduled disk clean-up skipped", "Another clean-up was already running.")
        return 3
    if options.scheduled and os.path.exists("/usr/bin/caffeinate"):
        # keep the Mac awake while this process lives; the in-use checks would be stale after a sleep
        subprocess.Popen(["/usr/bin/caffeinate", "-i", "-w", str(os.getpid())],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    signal.signal(signal.SIGTERM, on_term)
    signal.signal(signal.SIGINT, on_term)
    stamp = dt.datetime.now().strftime("%Y-%m-%d-%H%M%S")
    kind = "scheduled" if options.scheduled else ("apply" if apply else "preview")
    log = LOGS / f"{stamp}-{kind}.log"
    tee = subprocess.Popen(["tee", str(log)], stdin=subprocess.PIPE, text=True)
    sys.stdout = sys.stderr = tee.stdin
    last = LOGS / "last.log"
    try:
        if last.is_symlink() or last.exists():
            last.unlink()
        last.symlink_to(log)
    except OSError:
        pass
    ctx = Ctx(apply, options)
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
    interrupted = False
    try:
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
    except SystemExit:
        interrupted = True
        rc = 130
    finally:
        ctx.sync_journal()
        end = free_k()
        print()
        print("Time per step: " + ", ".join(times))
        rc = max(rc, int(ctx.errors > 0))
        prefix = "Stopped." if interrupted else "Done."
        print(f"{prefix} Free: {gb(start)} -> {gb(end)}; physical delta {(end-start)*1024/1e9:+.3f} GB; {ctx.errors} action errors."
              if apply else f"Preview {'stopped' if interrupted else 'done'}. Free: {gb(end)}.")
        print(f"Action journal: {STATE / (ctx.run_id + '-actions.jsonl')}; an intent without outcome needs inspection.")
        print("Concurrent writes can affect free-space delta. Stopping may leave partial cleanup.")
        print(f"Log: {log}")
        sys.stdout.flush()
        tee.stdin.close()
        tee.wait()
        if options.scheduled:
            freed = (end - start) * 1024 / 1e9
            notify("Scheduled disk clean-up " + ("stopped" if interrupted else "finished" if rc == 0 else "had problems"),
                   f"Free space {'+' if freed >= 0 else ''}{freed:.1f} GB, now {end * 1024 / 1e9:.0f} GB. "
                   + (f"Removed {len(ctx.worktrees_removed)} worktrees ({', '.join(ctx.worktrees_removed[:2])}"
                      f"{', …' if len(ctx.worktrees_removed) > 2 else ''}). " if ctx.worktrees_removed else "")
                   + ("" if rc == 0 else f"{ctx.errors} errors. ") + "Menu bar: Show last report.")
            n, total, limit = ctx.held_work or (0, 0.0, 0.0)
            if limit > 0 and total > limit and not interrupted:
                notify("Disk clean-up: work that is not on the server",
                       f"{n} working copies holding unpushed or uncommitted work use {total:.0f} GB, above your "
                       f"{limit:g} GB limit. They are never removed automatically. Menu bar: Show last report.")
    return rc


if __name__ == "__main__":
    sys.exit(main())
