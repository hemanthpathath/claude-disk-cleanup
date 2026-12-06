# Disk Cleanup

A macOS menu bar app for inspecting developer storage and removing verified disposable caches on
request. The normal cleanup action preserves source worktrees, chat history, databases, Docker
volumes, simulator device data and agent workspaces.

The menu bar shows current free space: orange below 100 GB and red below 50 GB. It starts at login
and refreshes that display every minute. **It does not schedule or run cleanup automatically.**

- **Preview cleanup** reports eligible cache files and items needing a separate decision.
- **Clean up now…** asks first, then removes Go/lint cache entries unused for a few hours, old
  download-cache files and eligible worktrees, and runs your configured commands. Uncertain items are skipped.
- **Clear recent Go/lint caches…** requires a separate confirmation that builds and their launchers
  are paused for the entire cleanup. This can clear recent Go/lint cache entries too.
- **Show last report**, **Open logs folder**, **Open settings…** show results and configuration.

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
- An open Claude chat, recent terminal transcript, running program or mounted container uses it.
- It has uncommitted or untracked work, a Git operation in progress, special index flags, a sparse
  checkout, submodules, its own refs, or commits absent from cached remote-tracking refs.
- Its history cannot be checked, it changed recently, or its activity changed after the preview.
- Its ignored content cannot be backed up completely within the configured size limit.

Ignored files are not discarded because their name resembles build output. Before removal the app
saves Git/reflog backup refs and a unique archive of ignored files, then verifies the archive. Keep
those backups until you have verified recovery. Remote checks use locally cached remote-tracking
refs; they do not prove the current contents of a server.

Restore a retired worktree with the exact backup ref printed in its report:

```bash
git worktree add <directory> <backup-ref>
```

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

Needs macOS 14+, Xcode command line tools (`xcode-select --install`), Python 3 and Git.

```bash
./build.sh && ./install.sh       # installs ~/Applications/DiskCleanup.app and the terminal command
./uninstall.sh                   # keeps settings, logs and backups
python3 tests/test_worktrees.py  # throwaway repository
python3 tests/test_caches.py     # throwaway home/cache paths
python3 tests/test_transcripts.py
```

The installed script is bundled in `~/Applications/DiskCleanup.app`. Rebuild and reinstall after
source changes. Logs are in `~/Library/Logs/DiskCleanup/`; `last.log` points to the newest report.
State and backups are in `~/Library/Application Support/DiskCleanup/`.

Transcript discovery caches folder references in `transcript-folders.json` and reads only new lines
on later runs. Replaced, shortened or changed transcripts are scanned again. Deleting that cache is
safe; the next report reconstructs it. Chat transcripts themselves are preserved.

## License

MIT, see [LICENSE](LICENSE).
