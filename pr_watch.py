#!/usr/bin/env python3
"""Watch GitHub PRs and start one Claude Code cloud session (Haiku) per PR.

Dry-run by default. Nothing is launched unless --live is given.

Run it from inside the repository to watch, or pass --repo-dir.

    python pr_watch.py                  one look, show what would be launched
    python pr_watch.py --live           one look, launch for real
    python pr_watch.py --live --watch   repeat every 150 seconds (Ctrl+C stops)
    python pr_watch.py --status         print the database
    python pr_watch.py --live --background   run all day with no window
    python pr_watch.py --stop           stop the background run
The background run writes to pr_watch.log next to this file.
    python pr_watch.py --reset 123      allow PR 123 to be launched again
    python pr_watch.py --release 123    stop a session early: free its place, archive it

At most 15 sessions are active at once (--max-sessions). A merged or closed PR
is removed from the database, which frees its place for another PR.
--pick chooses which unhandled PRs go first: newest (default), middle, oldest.

Each round does two things: collect() saves every PR in the database, then
find_unhandled_prs() picks PRs that still need a session.

handled=1 means the cloud session was created (not that the PR is fixed).
A launch that fails stays handled=0 and is tried again, at most 3 times. If it
is unclear whether a session was created, it is not retried: check claude.ai,
then --reset the PR.
"""

import argparse
import json
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent

# What each session is told. Override it with --prompt-file. Only the PR number is
# filled in: titles and bodies are written by other people and must not become
# instructions.
DEFAULT_PROMPT = """\
Complete pull request #{PR_NUMBER} of this repository.

Read its description, diff, comments, reviews and CI results, then fix failing
checks and valid review findings. Run the tests that cover what you change.
Resolve merge conflicts by merging the base branch, never by rebasing. Push only
to this pull request's own head branch. Subscribe to the pull request and handle
new failures, review comments and conflicts.

Never force-push, merge, close, or change draft status. If someone else pushes
while you work, or you cannot push to that branch, stop and report it.

This session is already named, so do not rename it.
"""
PROMPT_FILE = None  # set by --prompt-file
IDLE_HOURS = 2  # a newer commit suggests someone is still working on the PR
MAX_ATTEMPTS = 3
MAX_ACTIVE = 15
INTERVAL = 150  # seconds between checks
RATE_LIMIT_WAIT = 900  # back off this long when GitHub says the limit is hit
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)  # nothing pops up
LOG_FILE = HERE / "pr_watch.log"
LOCK_FILE = HERE / "pr_watch.lock"
STOP_FILE = HERE / "pr_watch.stop"
ARCHIVE_PROMPT = (
    "Stop your work on this pull request, stop watching it, and do not push "
    "anything further. Then archive this cloud session, and no other, using your "
    "session management tool. If you cannot, say why and do nothing else.")


class Unsure(RuntimeError):
    """A session may or may not exist, so retrying could create a second one."""


def prompt_for(number):
    text = PROMPT_FILE.read_text(encoding="utf-8") if PROMPT_FILE else DEFAULT_PROMPT
    return text.strip().replace("{PR_NUMBER}", str(number))


def now():
    return datetime.now().isoformat(timespec="seconds")


def log(message):
    print(f"[{now()}] {message}", flush=True)


def open_db(path):
    db = sqlite3.connect(path, timeout=30, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute(
        """CREATE TABLE IF NOT EXISTS prs (
            pr_id       INTEGER PRIMARY KEY,
            status      TEXT NOT NULL CHECK (status IN ('open','draft','closed')),
            handled     INTEGER NOT NULL DEFAULT 0 CHECK (handled IN (0,1)),
            author      TEXT,
            branch      TEXT,
            is_fork     INTEGER NOT NULL DEFAULT 0,
            launched_at TEXT,
            session     TEXT,
            error       TEXT,
            claimed_at  TEXT,
            attempts    INTEGER NOT NULL DEFAULT 0,
            released    INTEGER NOT NULL DEFAULT 0,
            title       TEXT,
            last_commit TEXT
        )"""
    )
    columns = {row["name"] for row in db.execute("PRAGMA table_info(prs)")}
    for column, kind in (("claimed_at", "TEXT"),
                         ("attempts", "INTEGER NOT NULL DEFAULT 0"),
                         ("released", "INTEGER NOT NULL DEFAULT 0"),
                         ("title", "TEXT"), ("last_commit", "TEXT")):
        if column not in columns:
            db.execute(f"ALTER TABLE prs ADD COLUMN {column} {kind}")
    return db


def gh(repo_dir, *args):
    result = subprocess.run(
        ["gh", *args], cwd=repo_dir, capture_output=True, creationflags=NO_WINDOW,
        encoding="utf-8", errors="replace", timeout=60,
    )
    if result.returncode != 0:
        raise RuntimeError(f"gh {' '.join(args[:2])} failed: {result.stderr.strip()}")
    return json.loads(result.stdout)


# One query returns everything a round needs, 100 PRs per request. Nothing else
# asks GitHub about individual PRs: the rest is read from the database.
QUERY = """query($owner: String!, $name: String!, $endCursor: String) {
  viewer { login }
  repository(owner: $owner, name: $name) {
    pullRequests(states: OPEN, first: 100, after: $endCursor) {
      pageInfo { hasNextPage endCursor }
      nodes {
        number isDraft title headRefName isCrossRepository
        author { login }
        commits(last: 1) { nodes { commit { committedDate } } }
      }
    }
  }
}"""


def open_prs(repo_dir):
    """Your login and every open PR. A failed page raises: no partial lists."""
    pages = gh(repo_dir, "api", "graphql", "--paginate", "--slurp",
               "-F", "owner={owner}", "-F", "name={repo}", "-f", f"query={QUERY}")
    return pages[0]["data"]["viewer"]["login"], [
        pr for page in pages
        for pr in page["data"]["repository"]["pullRequests"]["nodes"]]


def save(db, pr):
    commits = pr["commits"]["nodes"]
    db.execute(
        """INSERT INTO prs (pr_id, status, author, branch, is_fork, title, last_commit)
           VALUES (?,?,?,?,?,?,?)
           ON CONFLICT(pr_id) DO UPDATE SET status=excluded.status,
             author=excluded.author, branch=excluded.branch,
             is_fork=excluded.is_fork, title=excluded.title,
             last_commit=excluded.last_commit""",
        (pr["number"], "draft" if pr["isDraft"] else "open",
         (pr["author"] or {}).get("login", "ghost"), pr["headRefName"],
         int(pr["isCrossRepository"]), pr["title"],
         commits[-1]["commit"]["committedDate"] if commits else None),
    )


def ask_archive(number, url):
    """Ask a session to archive itself. Never fails the round: the place is freed
    either way. The session may still wait for someone to approve the archive."""
    session = url.rsplit("/", 1)[-1]
    try:
        result = subprocess.run(
            [claude_exe(), "-p", ARCHIVE_PROMPT, "--cloud", session,
             "--output-format", "json"],
            stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8",
            creationflags=NO_WINDOW,
            errors="replace", timeout=180)
        if result.returncode != 0:
            raise RuntimeError((result.stdout + result.stderr).strip()[:300])
    except Exception as error:
        log(f"PR {number}: archive request not sent ({error}). Check {url}")
    else:
        log(f"PR {number}: archive requested. Approve it if asked: {url}")


def collect(db, repo_dir, live):
    """Save every open PR and drop the rest. Returns your login and open numbers."""
    login, listed = open_prs(repo_dir)
    db.execute("BEGIN")
    for pr in listed:
        save(db, pr)
    db.execute("COMMIT")
    seen = {pr["number"] for pr in listed}
    for row in db.execute("SELECT pr_id, handled, released FROM prs").fetchall():
        number = row["pr_id"]
        if number in seen:
            continue
        active = row["handled"] and not row["released"]
        if active and not live:
            log(f"PR {number} merged or closed: a live run would remove it")
            continue
        db.execute("DELETE FROM prs WHERE pr_id=?", (number,))
        if active:
            log(f"PR {number} merged or closed: removed, its place is free")
    return login, seen


def sessions_used(db):
    """Active places: sessions of open PRs, plus launches not yet settled."""
    return db.execute("SELECT COUNT(*) FROM prs WHERE (handled=1 AND released=0) "
                      "OR claimed_at IS NOT NULL").fetchone()[0]


def in_pick_order(rows, pick, free):
    """rows are newest first. "middle" starts where a centred block of `free` would."""
    if pick == "oldest":
        return rows[::-1]
    if pick == "middle":
        start = max((len(rows) - free) // 2, 0)
        return rows[start:] + rows[:start]
    return rows


def find_unhandled_prs(db, in_scope, author):
    rows = db.execute(
        """SELECT * FROM prs WHERE handled=0 AND claimed_at IS NULL
           AND attempts < ? AND status IN ('open','draft') AND is_fork=0
           ORDER BY pr_id DESC""", (MAX_ATTEMPTS,)
    ).fetchall()
    return [row for row in rows if row["pr_id"] in in_scope
            and author in ("any", row["author"])]


def recently_active(row):
    """Uses the commit time saved by the last collect: no request to GitHub."""
    if not row["last_commit"]:
        return False
    last = datetime.fromisoformat(row["last_commit"].replace("Z", "+00:00"))
    return datetime.now(timezone.utc) - last < timedelta(hours=IDLE_HOURS)


def claim(db, number, cap):
    """Reserve one PR, atomically, so two copies cannot both launch it."""
    db.execute("BEGIN IMMEDIATE")
    changed = 0
    if sessions_used(db) < cap:
        changed = db.execute(
            "UPDATE prs SET claimed_at=? "
            "WHERE pr_id=? AND handled=0 AND claimed_at IS NULL",
            (now(), number),
        ).rowcount
    db.execute("COMMIT")
    return changed == 1


def claude_exe():
    """The real program. A .cmd shim would cut the prompt at its first newline."""
    found = shutil.which("claude") or "claude"
    if found.lower().endswith((".cmd", ".bat", ".ps1")):
        real = (Path(found).parent / "node_modules" / "@anthropic-ai"
                / "claude-code" / "bin" / "claude.exe")
        if not real.exists():
            raise RuntimeError(f"claude.exe not found next to {found}")
        return str(real)
    return found


def session_name(number, title):
    """"PR #123: title", set at launch so the session never has to rename itself."""
    if not title:
        return f"PR #{number}"
    return f"PR #{number}: {' '.join(title.split())}"[:120]


def command_for(number, debug_log=None, name=None):
    exe = claude_exe()
    command = [exe, "--model", "haiku", "--name", name or f"PR #{number}"]
    if debug_log:
        command += ["--debug-file", str(debug_log)]
    return command + ["--cloud", prompt_for(number)]


def git(repo_dir, *args, check=True):
    result = subprocess.run(
        ["git", *args], cwd=repo_dir, capture_output=True, creationflags=NO_WINDOW,
        encoding="utf-8", errors="replace", timeout=300,
    )
    if check and result.returncode != 0:
        raise RuntimeError(f"git {' '.join(args[:2])} failed: {result.stderr.strip()}")
    return result.returncode


@contextmanager
def on_branch(repo_dir, branch):
    """A throwaway worktree on the PR branch.

    A cloud session starts on the branch of the folder it is launched from.
    Your own checkout is never switched and no local branch is moved.
    """
    git(repo_dir, "fetch", "origin", branch)
    with tempfile.TemporaryDirectory(prefix="pr-watch-") as parent:
        folder = str(Path(parent) / "wt")
        existed = git(repo_dir, "show-ref", "--verify", "--quiet",
                      f"refs/heads/{branch}", check=False) == 0
        add = ["worktree", "add"]
        if existed:
            add += ["--force", folder, branch]
        else:
            add += ["--track", "-b", branch, folder, f"origin/{branch}"]
        try:
            git(repo_dir, *add)
            yield folder
        finally:
            git(repo_dir, "worktree", "remove", "--force", folder, check=False)
            if not existed:
                git(repo_dir, "branch", "-D", branch, check=False)


def launch(number, branch, repo_dir, title=None):
    """Start the cloud session and return its URL.

    "claude --cloud" refuses to run with captured output, so on Windows it gets
    its own hidden console and the session ID is read from its debug log.
    """
    with on_branch(repo_dir, branch) as folder, \
            tempfile.TemporaryDirectory(prefix="pr-watch-log-") as logs:
        debug_log = Path(logs) / "claude.log"
        try:
            code = subprocess.run(
                command_for(number, debug_log, session_name(number, title)),
                cwd=folder, timeout=600,
                creationflags=NO_WINDOW,  # a real but invisible terminal
            ).returncode
        except subprocess.TimeoutExpired:
            raise Unsure("claude did not finish within 600 seconds")
        text = (debug_log.read_text(encoding="utf-8", errors="replace")
                if debug_log.exists() else "")
    found = re.search(r"\b(?:cse|session)_(01[A-Za-z0-9]{8,})", text)
    if code == 0 and found:
        return f"https://claude.ai/code/session_{found.group(1)}"
    if code == 0 or found:
        raise Unsure(f"claude exited {code}; session ID found: {bool(found)}")
    raise RuntimeError(
        f"claude exited {code} without creating a session. Run the command "
        "from a dry run in a terminal to see its error.")


def tick(db, args):
    login, in_scope = collect(db, args.repo_dir, args.live)
    author = login if args.author == "@me" else args.author
    if args.only:
        in_scope &= {args.only}
    free = max(args.max_sessions - sessions_used(db), 0)
    chosen = []
    busy = 0
    candidates = find_unhandled_prs(db, in_scope, author)
    for row in in_pick_order(candidates, args.pick, free):
        if len(chosen) >= free:
            break
        if recently_active(row):
            busy += 1
            continue
        chosen.append(row)
    log(f"{len(in_scope)} open PRs collected, {len(chosen)} to launch"
        + f" ({sessions_used(db)} of {args.max_sessions} places in use"
        f", {busy} skipped for a recent commit)")
    for row in chosen:
        number = row["pr_id"]
        if not args.live:
            log(f"DRY-RUN PR {number} ({row['status']}, {row['author']}, "
                f"{row['branch']})")
            print(f"  would start a Haiku cloud session for PR {number}")
            continue
        if not claim(db, number, args.max_sessions):
            continue
        try:
            url = launch(number, row["branch"], args.repo_dir, row["title"])
        except Unsure as error:  # keep the claim: never risk a duplicate
            db.execute("UPDATE prs SET error=? WHERE pr_id=?",
                       (f"UNSURE, check claude.ai: {error}"[:2000], number))
            log(f"PR {number} outcome UNKNOWN, not retrying: {error}")
        except Exception as error:  # nothing was created: try again next round
            db.execute("UPDATE prs SET claimed_at=NULL, attempts=attempts+1, "
                       "error=? WHERE pr_id=?", (str(error)[:2000], number))
            log(f"PR {number} launch FAILED (attempt "
                f"{row['attempts'] + 1} of {MAX_ATTEMPTS}): {error}")
        else:
            db.execute("UPDATE prs SET handled=1, claimed_at=NULL, error=NULL, "
                       "launched_at=?, session=? WHERE pr_id=?",
                       (now(), url, number))
            log(f"PR {number} launched: {url}")


def show(db):
    print(f"{'pr_id':>6}  {'status':<6}  {'handled':<7}  {'author':<18}  session / error")
    for row in db.execute("SELECT * FROM prs ORDER BY handled DESC, pr_id DESC"):
        note = (row["error"] or row["session"] or "").replace("\n", " ")
        print(f"{row['pr_id']:>6}  {row['status']:<6}  "
              f"{str(bool(row['handled'])).lower():<7}  {row['author']:<18}  {note[:80]}")


def take_lock():
    """Held for as long as a watch runs, so only one runs. None if already held."""
    handle = open(LOCK_FILE, "a+")
    try:
        if sys.platform == "win32":
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle


def start_background(argv):
    lock = take_lock()
    if lock is None:
        print("Already running. Use --stop first.")
        return 1
    lock.close()
    python = Path(sys.executable).with_name("pythonw.exe")
    subprocess.Popen(
        [str(python if python.exists() else sys.executable), str(Path(__file__).resolve()),
         *[a for a in argv if a != "--background"], "--watch"],
        creationflags=getattr(subprocess, "DETACHED_PROCESS", 0),
        start_new_session=sys.platform != "win32")
    print(f"Running in the background. Log: {LOG_FILE}. Stop with --stop.")
    return 0


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if sys.stdout is None:  # started by pythonw: there is no console
        sys.stdout = sys.stderr = open(LOG_FILE, "a", encoding="utf-8", buffering=1)
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--live", action="store_true", help="really launch sessions")
    parser.add_argument("--watch", action="store_true", help="repeat until Ctrl+C")
    parser.add_argument("--interval", type=int, default=INTERVAL,
                        help="seconds between checks (default: 150)")
    parser.add_argument("--max-sessions", type=int, default=MAX_ACTIVE,
                        help="most sessions active at once (default: 15)")
    parser.add_argument("--pick", choices=["newest", "middle", "oldest"],
                        default="newest", help="which unhandled PRs go first")
    parser.add_argument("--release", type=int, metavar="PR")
    parser.add_argument("--author", default="@me",
                        help="launch only for this author's PRs; 'any' for everyone")
    parser.add_argument("--only", type=int, metavar="PR", help="consider just this PR")
    parser.add_argument("--repo-dir", type=Path, default=Path.cwd(),
                        help="clone to watch (default: current folder)")
    parser.add_argument("--prompt-file", type=Path,
                        help="your own prompt; {PR_NUMBER} is filled in")
    parser.add_argument("--db", type=Path,
                        help="default: prs-<repository folder>.db next to the script")
    parser.add_argument("--status", action="store_true")
    parser.add_argument("--background", action="store_true",
                        help="run the watch with no window")
    parser.add_argument("--stop", action="store_true", help="stop the watch")
    parser.add_argument("--reset", type=int, metavar="PR")
    args = parser.parse_args(argv)
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    if not (args.repo_dir / ".git").exists():
        print(f"{args.repo_dir} is not a Git repository. Use --repo-dir.")
        return 1
    # One database per repository: PR numbers from two must never mix.
    args.db = args.db or HERE / f"prs-{args.repo_dir.resolve().name}.db"
    if args.prompt_file:
        global PROMPT_FILE
        PROMPT_FILE = args.prompt_file.resolve()
        if not PROMPT_FILE.is_file():
            print(f"No prompt file at {PROMPT_FILE}")
            return 1
    if args.stop:
        lock = take_lock()
        if lock:
            lock.close()
            print("Nothing is running.")
        else:
            STOP_FILE.touch()
            print("Stopping after the current round.")
        return 0
    if args.background:
        return start_background(argv)
    with closing(open_db(args.db)) as db:
        return serve(db, args)


def serve(db, args):
    if args.status:
        show(db)
        return 0
    if args.reset is not None:
        changed = db.execute(
            "UPDATE prs SET handled=0, launched_at=NULL, session=NULL, error=NULL, "
            "claimed_at=NULL, attempts=0, released=0 "
            "WHERE pr_id=?", (args.reset,)).rowcount
        print(f"PR {args.reset} {'reset' if changed else 'is not in the database'}")
        return 0 if changed else 1

    if args.release is not None:
        row = db.execute("SELECT session FROM prs WHERE pr_id=? AND handled=1",
                         (args.release,)).fetchone()
        changed = db.execute("UPDATE prs SET released=1 WHERE pr_id=? AND handled=1",
                             (args.release,)).rowcount
        print(f"PR {args.release}: " + ("place freed; it will not be launched again"
                                        if changed else "has no session to release"))
        if row and row["session"]:
            ask_archive(args.release, row["session"])
        return 0 if changed else 1

    log("LIVE" if args.live else "DRY-RUN (add --live to launch)")
    lock = None
    if args.watch:
        lock = take_lock()
        if lock is None:
            print("Another watch is already running. Use --stop first.")
            return 1
        STOP_FILE.unlink(missing_ok=True)
    while True:
        wait = args.interval
        try:
            tick(db, args)
        except Exception as error:
            log(f"check failed: {error}")
            if "rate limit" in str(error).lower():
                wait = max(wait, RATE_LIMIT_WAIT)
                log(f"waiting {wait} seconds before asking GitHub again")
            if not args.watch:
                return 1
        if not args.watch:
            return 0
        for _ in range(wait):
            if STOP_FILE.exists():
                STOP_FILE.unlink(missing_ok=True)
                log("stopped")
                return 0
            time.sleep(1)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(0)
