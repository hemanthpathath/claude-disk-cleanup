# Disk Cleanup

A macOS menu bar app for people who build and test with Claude Code. Parallel chats and their
helper agents leave behind git worktrees (each with its own `node_modules`, build output and Docker
stacks), and builds fill shared caches. This frees that space on demand without losing work or chat
history.

The menu bar shows a drive icon and free space (red under 50 GB). Menu:

- **Preview cleanup** says what each step would free. Changes nothing.
- **Clean up now…** asks first, then does it (a few minutes). A notification says what was freed.
- **Show last report**, **Open logs folder**, **Open settings…**

From a terminal: `disk-cleanup` (preview) or `disk-cleanup --apply`.

## What it removes

| Step | Removed | Kept |
| --- | --- | --- |
| Worktrees made by Claude (under `.claude/worktrees/`, holding a Claude helper lock, or recorded by the Claude app) plus any you opt in with `clean_also` | when clean, every commit is on a remote, and unused for a day | see the list below |
| Go build cache | entries unused for 6 hours (Go refreshes used ones hourly), each re-checked just before it is deleted | everything a running build uses |
| golangci-lint, npm, pip, Yarn caches | whole cache, only when over 5 GB (`cache_wipe_min_gb`) | smaller caches; a cache a running program has open |
| Xcode DerivedData, Homebrew downloads | untouched for 14 days | the rest |
| Docker | stopped compose stacks whose folder is gone (seen gone on two runs), untagged images, build cache older than 7 days | running stacks, **volumes** |
| Agent run folders (`run_dirs`) | a run's `workspace` older than 14 days once the run has finished | the run's brief, record and turns |
| Your own commands (`[commands]`) | whatever they do, e.g. a dev tool's own clean-up of databases it made for gone worktrees | |

A worktree is **kept** if any of these hold:

- it is the repository's main checkout, or matches `protect` in settings, or is under `never`
- it was not made by Claude and is not in `clean_also`
- an open Claude chat (or a terminal chat with a recent transcript) uses it as its folder
- a running program has a file in it, or a running container mounts it
- a Claude helper lock whose chat process is still running (checked by process id and start time)
- uncommitted or untracked files, a merge/rebase/cherry-pick/bisect in progress, files marked
  skip-worktree or assume-unchanged, a sparse checkout, submodules, refs of its own
- a commit that is on no remote, or more than 50 commits only its history log remembers
- more than 50 MB of ignored files that are not build output (a local database, data files)
- it changed in the last 24 hours, or changed between the scan and the removal

Before removing one it writes `refs/backup/disk-cleanup/<date>/<name>` (and one ref per commit only its
history log had) in the repository, and saves small ignored files such as `.env` to
`~/Library/Application Support/DiskCleanup/backups/<date>/`. Restore with
`git worktree add <dir> refs/backup/disk-cleanup/<date>/<name>`. Backup refs keep the commits
alive until you delete them.

It never touches chat transcripts (`~/.claude`), the Claude app's data, other users' repositories or
anything under `never`. Big folders it cannot judge (`~/.codex`, Docker's disk image, simulators,
anything in `report`) are listed at the end of each report for you to decide on.

**To clean up after a chat:** archive it in the Claude app, then run Clean up.

## Settings

`~/.config/disk-cleanup/config.ini`, written on first run (menu: Open settings…). One path or command per line, indented under its key; comments go on their own line. Example:

```ini
[limits]
# terminal chats: a transcript this recent protects its folder
chat_days = 14
idle_hours = 24
go_idle_hours = 6
run_days = 14
# lint, npm, pip and Yarn caches are wiped whole only above this size
cache_wipe_min_gb = 5
ignored_backup_mb = 50

[paths]
# your own long-lived working copies, never removed
protect =
    ~/code/app/workspace-*
# worktrees not made by Claude that may be cleaned too
clean_also =
# nothing under these is ever removed
never =
# extra repositories (others are found from the folders chats use)
repos =
# big folders to list in the report for you to decide on
report =
# agent run folders: <dir>/<run>/workspace is removed when old and finished
run_dirs =

[commands]
# shell commands run from your home folder right after the worktree step,
# so a tool can clear what it made for worktrees that are now gone
after_clean =
    cd ~/code/app && mytool gc --yes
after_preview =
    cd ~/code/app && mytool gc --dry-run
```

## Install

Needs macOS 14+, Xcode command line tools (`xcode-select --install`), git.

```bash
./build.sh && ./install.sh      # app to ~/Applications, starts at login, `disk-cleanup` command
./uninstall.sh                  # keeps settings, logs and backups
python3 tests/test_worktrees.py # end-to-end test on a throwaway repository
python3 tests/test_caches.py    # cache step on a throwaway home folder
python3 tests/test_transcripts.py # remembered transcript scan
```

Logs: `~/Library/Logs/DiskCleanup/`, newest at `last.log`. Each step's time is in the log, with a summary line at the end.

To stay fast it remembers which folders each chat transcript names, in
`~/Library/Application Support/DiskCleanup/transcript-folders.json`, and later reads only lines added
since. A transcript that was replaced, shrank or changed is read in full again. Deleting the file is
safe; the next run reads everything. Sizes of the big report-only folders are measured at most once a
day (`report-sizes.json`, same folder) and shown with their age.

## License

MIT, see [LICENSE](LICENSE).
