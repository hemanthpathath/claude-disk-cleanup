# Disk Cleanup

A macOS menu bar app for inspecting developer storage and removing verified disposable caches on
request. The normal cleanup action preserves source worktrees, chat history, databases, Docker
volumes, simulator device data and agent workspaces.

The menu bar shows current free space: orange below 100 GB and red below 50 GB. It starts at login
and refreshes that display every minute. It cleans up only when you ask, or daily at a time you choose
(**Schedule daily clean-up**, off by default).

- **Preview cleanup** reports eligible cache files and items needing a separate decision.
- **Clean up now…** asks first, then removes Go/lint cache entries unused for a few hours, old
  download-cache files and eligible worktrees, and runs your configured commands. Uncertain items are skipped.
- **Clear recent Go/lint caches…** requires a separate confirmation that builds and their launchers
  are paused for the entire cleanup. This can clear recent Go/lint cache entries too.
- **Schedule daily clean-up** runs the same clean-up every day at a time you pick (see below).
- **Show last report**, **Open logs folder**, **Open settings…** show results and configuration.

## Daily clean-up

```bash
disk-cleanup --schedule 11:00     # every day at 11:00
disk-cleanup --schedule-status    # "daily at 11:00" or "off"
disk-cleanup --schedule off
```

This installs a LaunchAgent (`~/Library/LaunchAgents/local.disk-cleanup.scheduled.plist`); a time missed while
the Mac sleeps runs when it wakes. Nobody watches a scheduled run, so it is stricter than one you start:

- It is skipped on battery power, keeps the Mac awake while it runs, and posts a notification with the result.
- It removes worktrees only under rules you have confirmed: after any change to the rules or to `[limits]`
  and `[paths]` it removes none until you run **Clean up now…** once yourself.
- If more than `scheduled_max_worktrees` (10) qualify, it removes none and says so in the report.
- Worktrees holding work that is on no remote (uncommitted files or unpushed commits) are never removed.
  Every report lists them with their sizes. When together they use more than `unpushed_work_gb` (20, under
  `[alerts]`; 0 turns it off), a scheduled run sends a second notification saying so.
- It does not run your `[commands]` unless `run_when_scheduled = yes`.
- If another clean-up is running, it stops at once (the report says so).

The completion notification reports the observed change in free space. Other applications may write
or remove files during a run, so that change is distinct from the allocation of files removed by this
app. Cancellation or a failed step can leave some cleanup completed; inspect the report and action
journal before retrying.

## Normal cleanup

```bash
disk-cleanup          # preview
disk-cleanup --apply  # verified disposable caches only
```

Only known cache formats are eligible. The normal action uses an age floor, checks current build
activity and open files, and rechecks each file's identity before deletion. If activity inspection
fails, cleanup is skipped. Cache cleanup can make later builds or dependency downloads slower.

pnpm registry metadata JSON, pip HTTP hash entries and npm content-addressed download files use a
seven-day retention floor.

The Go and golangci-lint hash caches drop entries unused for `go_idle_hours` (default 3, minimum 2).
Go refreshes an entry's timestamp whenever it is used and the timestamp is over an hour old, so an
older entry has not served any build since. Go trims its own cache the same way while other builds
run, and a missing entry is only a cache miss, so this does not wait for builds to stop. Each file
is re-checked just before removal.

Source repositories, unknown ignored files, task outputs, chat transcripts and SQLite history
files are not cache candidates. A directory named `build`, `bin`, `out` or `.cache` is not proof that
its contents are reproducible. Project-local generated folders require a separate reviewed inventory and are never
removed by their name alone. Docker resources, Xcode products, Homebrew downloads, simulator devices
and finished agent workspaces are report-only.

### Coordinated idle-cache cleanup

Use **Clear recent Go/lint caches…** only after coordinating a window in which all Go/lint build
and test jobs, agents, schedulers and other launchers sharing the cache are paused. Keep them paused
until cleanup finishes or stops. The separate **Builds paused — clear caches** button confirms this
coordination; Cancel runs nothing. The engine can still refuse cleanup when it detects activity.

The terminal offers the same explicit idle-cache mode:

```bash
disk-cleanup --idle-caches --builds-paused          # preview the idle-cache policy
disk-cleanup --apply --idle-caches --builds-paused  # remove eligible hash-cache files
```

`--builds-paused` is your confirmation that this coordination has happened. It does not pause jobs
for you. The tool still checks processes and open files and can abort when activity changes. The menu
bar's normal **Clean up now…** action never passes these flags; only the separately confirmed recent-cache
action does. README, trim metadata, fuzz data, executable output
directories and unknown cache formats are preserved.

## Worktrees and your own commands

**Clean up now…** and `disk-cleanup --apply` also retire eligible worktrees and run the commands in
`[commands]` (writing a command there is the opt-in; `after_preview` runs on Preview). Commands
run outside the app's protection rules, so review each one yourself.

### Worktree retirement

A worktree is preserved if any of these hold:

- It is the main checkout, matches `protect`, contains a protected descendant, or overlaps `never`.
- It was not made by Claude and was not opted in through `clean_also`.
- An open Claude chat, recent terminal transcript, running program or mounted container uses it. A chat
  left open but unused for `open_chat_idle_days` (14; its last activity in the app record, the record
  and its transcripts) no longer counts; a program still running there always does. Chats that wake on a
  schedule of their own are not visible to this check.
- It has uncommitted or untracked work, a Git operation in progress, special index flags, a sparse
  checkout, initialised submodules (submodule data in its git folder, or any file in a submodule path from
  `.gitmodules` or the index), its own refs, or commits absent from cached remote-tracking refs. A
  `.gitmodules` file whose submodules were never set up holds no data and does not keep a worktree; this
  is checked again just before removal.
- Its history cannot be checked, it changed recently, or its activity changed after the preview.
- Its ignored content cannot be backed up completely within the configured size limit.

Ignored files are archived, except folders listed in `regenerable` (default `node_modules`, `.next`,
`.turbo` and Python caches): those are reinstalled by a package manager or rebuilt, so they are neither
archived nor counted toward `ignored_backup_mb`. `node_modules` qualifies only with a pnpm or npm marker
file and no unsaved pnpm patch (`.pnpm_patches`); edits made by hand inside `node_modules` (for example a
patch-package edit not yet saved to `patches/`) are not detected. Every ignored folder, reinstallable or
not, is still searched for a repository inside it, which keeps the worktree. Name matching is exact; a
`build`, `dist` or `.cache` folder is always archived. Before removal the app
saves Git/reflog backup refs and a unique archive of ignored files, then verifies the archive. Keep
those backups until you have verified recovery. Remote checks use locally cached remote-tracking
refs; they do not prove the current contents of a server.

Restore a retired worktree with the exact backup ref printed in its report:

```bash
git worktree add <directory> <backup-ref>
```

### Folders a chat marked as finished

A chat knows when its work is done; this app cannot tell that from the outside. So a chat's end-of-work
clean-up (the `finish-chat` skill) leaves a tag for its folder in `~/.claude/finished-chats/`: one small JSON
file naming the folder, its branch and commit, the time, what the clean-up verified, and what is allowed
(`remove`, or only `trim` when work is still held there).

A tag is a reason to look, never permission. It counts only while it still fits the folder: same branch,
same commit, and nothing touched since it was written. A tag that no longer fits is ignored and named in
the report. Every rule above still applies, with these differences for a tagged folder:

- The `idle_hours` wait becomes `finished_grace_minutes` (15).
- A chat record left open no longer protects it. A program still running in it always does.
- Work that landed by squash is recognised. Its commits are on no remote, but merging them into the server's
  main branch, as last fetched, would change nothing. The tag has to claim this and the app checks it; the
  commit still gets a backup ref and the branch stays.
- A tagged folder that must still be kept (work only there, a pull request still open) is trimmed: its
  reinstallable folders, the same `regenerable` names and markers as above, are removed. Nothing else in it
  is touched.

The report lists tagged folders that are kept, with the reason, and what would be trimmed. Tags whose folder
is gone are dropped. A scheduled run does none of this until a Clean up you started has confirmed the rules.
Set `finished_grace_minutes = 0` to ignore tags.

## Settings and reporting

Settings live at `~/.config/disk-cleanup/config.ini`, written on first run. Use **Open settings…** or
`disk-cleanup --init-config` to locate it. Paths support `~` and `* ? []` globs. Put each path or command
on its own indented line; comments go on separate lines.

```ini
[limits]
chat_days = 14
idle_hours = 24
go_idle_hours = 3
run_days = 14
ignored_backup_mb = 50
open_chat_idle_days = 14
scheduled_max_worktrees = 10

[paths]
# Source worktrees preserved during retirement.
protect =
    ~/code/app/workspace-*
# Additional worktrees eligible for explicit retirement.
clean_also =
# Preserve these paths and their descendants.
never =
    ~/code/app/important-data
repos =
report =
    ~/code/app/large-artifacts
# Finished workspaces are listed, not automatically deleted.
run_dirs =
    ~/.local/share/my-agent/runs

[commands]
# after_clean runs on Clean up; after_preview on Preview (give a dry-run form there).
after_clean =
after_preview =
# a scheduled run skips your commands unless this is yes
run_when_scheduled = no
# commands the daily scheduled run does run, whatever the line above says; list only ones that are safe
# with nobody watching
after_scheduled =
```

Reports separate AI history and databases from generated artifacts, worktrees and caches. Broad
report-only folder sizes are cached with their measurement time. A significant free-space drop
invalidates stale measurements; use `disk-cleanup --refresh-report` to request fresh sizes.

Folder sizes are **GiB** (2³⁰ bytes). The menu bar uses decimal **GB** (10⁹ bytes). APFS clones and
hard-linked files share storage, so folder totals are estimates rather than uniquely reclaimable
bytes. Do not add parent and child rows, mounted simulator volumes and their backing images, or
Docker's host disk image and the contents inside that image. Measure physical free space before and
after cleanup to establish the observed result.

Reports and action records can contain local paths. Git ignored-file backups can contain `.env`
files or other sensitive local data; keep them private. They are local and are not uploaded by this
app.

## Install and verify

Needs macOS 14+, Xcode command line tools (`xcode-select --install`), Python 3 and Git. The app and the
daily job use Homebrew's Python, then the command line tools' copy; `/usr/bin/python3` is Apple's stub,
which refuses to run until the Xcode licence is accepted, so it is the last choice. `build.sh` falls back to
the command line tools compiler for the same reason.

```bash
./build.sh && ./install.sh       # installs ~/Applications/DiskCleanup.app and the terminal command
./uninstall.sh                   # keeps settings, logs and backups
python3 tests/test_worktrees.py  # throwaway repository
python3 tests/test_caches.py     # throwaway home/cache paths
python3 tests/test_transcripts.py
python3 tests/test_schedule.py   # throwaway LaunchAgents folder, launchctl stubbed
```

The installed script is bundled in `~/Applications/DiskCleanup.app`. Rebuild and reinstall after
source changes. Logs are in `~/Library/Logs/DiskCleanup/`; `last.log` points to the newest report.
State and backups are in `~/Library/Application Support/DiskCleanup/`.

Transcript discovery caches folder references in `transcript-folders.json` and reads only new lines
on later runs. Replaced, shortened or changed transcripts are scanned again. Deleting that cache is
safe; the next report reconstructs it. Chat transcripts themselves are preserved.

## License

MIT, see [LICENSE](LICENSE).
