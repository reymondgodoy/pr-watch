# pr-watch

One Python script that starts a [Claude Code](https://claude.com/claude-code) cloud session for each open pull request that does not have one yet.

It keeps a local SQLite database, so a pull request is not given a second session, and it keeps no more than a set number of sessions active.

```
every 150 seconds:
    one GitHub query      -> save the open PRs
    merged or closed PRs  -> remove them, freeing their place
    free places           -> pick unhandled PRs (newest, middle or oldest)
    one cloud session each -> handled=true once the session exists
```

## Requirements

- **Windows.** macOS and Linux are untested, and background runs will likely not work there.
- Python 3.11 or newer (no extra packages)
- Git
- [GitHub CLI](https://cli.github.com/), signed in with `gh auth login`
- Claude Code, signed in to claude.ai, with cloud sessions available on your plan
- A local clone of the repository you want to watch

## How to use it

Download or clone this repository into its own folder, for example `C:\tools\pr-watch`. Run the script from inside the clone you want to watch, or add `--repo-dir "C:\path\to\clone"`.

### First, set your prompt

`.agents/prompt.md` is what every session is told. It ships containing only the word `prompt`. Replace it with your own instructions, and put `{PR_NUMBER}` where the pull request number belongs. `--live` refuses to run until you do.

For example:

```
Complete pull request #{PR_NUMBER} of this repository. Fix its failing checks and
valid review findings, and push only to its own branch. Never merge, force-push,
or close it. This session is already named, so do not rename it.
```

```powershell
# 1. Preview. Launches nothing.
python C:\tools\pr-watch\pr_watch.py --max-sessions 1

# 2. Start one real session and check it.
python C:\tools\pr-watch\pr_watch.py --live --max-sessions 1

# 3. Run all day with no window.
python C:\tools\pr-watch\pr_watch.py --live --background --pick middle

# 4. Stop. It finishes the current round first.
python C:\tools\pr-watch\pr_watch.py --stop
```

Nothing is launched without `--live`.

| Option | Meaning |
|---|---|
| `--max-sessions N` | Most sessions active at once (default 15) |
| `--pick newest\|middle\|oldest` | Which waiting PRs go first (default `newest`) |
| `--author LOGIN\|any` | Whose PRs get sessions (default: your own) |
| `--only PR` | Consider only this PR |
| `--prompt-file FILE` | Use another prompt file instead of `.agents/prompt.md` |
| `--interval SECONDS` | Time between checks (default 150) |
| `--repo-dir DIR` | Clone to watch (default: current folder) |
| `--status` | Print the database |
| `--release PR` | Free the place of a session you stop early, and ask it to archive |
| `--reset PR` | Allow a PR to be launched again |

`--status`, `--release` and `--reset` need the same repository folder (or `--repo-dir`) as the run they refer to.

Which PRs are picked: open or draft, not from a fork, without a session, and with no commit in the last 2 hours.

The database `prs-<repository folder>.db` and the log `pr_watch.log` are written next to the script.

## Or put it inside your project

1. Copy `pr_watch.py` into the root of your project (the folder that contains `.git`).
2. Copy `.agents/prompt.md` to `.agents/prompt.md` in that same root, and write your prompt in it. If your project already has an `.agents` folder, add only the file.
3. Add these lines to your project's `.gitignore`, so Git does not pick up the database and logs:

```
/prs-*.db*
/pr_watch.log
/pr_watch.lock
/pr_watch.stop
```

4. From the project root, preview and then run it:

```powershell
python pr_watch.py --max-sessions 1
```

```powershell
python pr_watch.py --live --max-sessions 1
```

Commit `pr_watch.py`, `.agents/prompt.md` and `.gitignore` if your team should have them. If your `.gitignore` excludes hidden folders, add `!.agents/` so the prompt is not left out.

## Running without clicks

1. In a cloud session, open the pull request **⋯** menu, choose **Auto-archive settings**, and turn it on for merged and closed PRs if offered.
2. Install the Claude GitHub App on the repository so sessions can react to CI failures and review comments.
3. Choose the sessions' permission mode in the app. Some actions can still ask.

## Limitations

- **It spends money or plan usage, and it pushes code.** Each session works on a real pull request. Start with `--max-sessions 1`.
- A place frees up only when a PR is merged or closed. Sessions never merge.
- `handled` means a session was created, not that the PR is fixed.
- The database is local. Another computer does not know which PRs already have sessions.
- A session that has not committed yet is not detected, so two sessions can still collide.
- Cloud sessions use the same GitHub rate limit as your account. After a limit error the script waits 15 minutes.
- If a launch is interrupted, the PR is held as unknown. Check claude.ai, then use `--reset`.
- It does not restart after a reboot.
- A prompt with several lines is passed to `claude.exe` directly, which an npm or native install provides.
