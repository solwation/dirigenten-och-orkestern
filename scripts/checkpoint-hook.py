#!/usr/bin/env python3
"""Claude Code hook: save unfinished work without the agent having to remember it.

Runs scripts/checkpoint.sh for the claimed checkouts this Claude session works in: after a
tool call when about 10 minutes have passed since the last commit or save, and always when
the turn or the session ends. Register it for PostToolUse, Stop, StopFailure (a usage limit
or another API error ended the turn) and SessionEnd; INSTALL.md has the settings.

A checkout counts as claimed when its git directory has an orchestra-claim marker. It
belongs to the Claude session that creates it or first works in it; another one takes it
over by editing a file there, when the marker changes, or after 4 quiet hours. Only tracked files and new
files written with the file tools are saved. Left alone: main, a detached HEAD, a deliver-*
branch, a merge, squash or rebase in progress, and an issue branch deleted on origin.

ORCHESTRA_CHECKPOINT_MINUTES sets the interval; 0 turns the hook off. The hook always exits
0: a failure is reported, never a reason to stop the work.
"""
from fnmatch import fnmatch
import json
import os
from pathlib import Path
import subprocess
import sys
import time

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None
    import msvcrt

CHECKPOINT = Path(__file__).resolve().with_name("checkpoint.sh")
OWNER_LIMIT = 4 * 3600
NEW_MARKER = 600
NAMED, INSIDE, EDITED = range(3)  # how an event concerns a checkout
SECRETS = (".env", ".env.*", "*.pem", "*.key", "*.pfx", "*.p12", "*.kdbx", "id_rsa*",
           "id_ed25519*", ".npmrc", ".netrc", "*.publishsettings", "local.settings.json",
           "*secret*", "*credential*")
TEMPLATES = ("*.example", "*.sample", "*.template")
IN_PROGRESS = ("MERGE_HEAD", "SQUASH_MSG", "CHERRY_PICK_HEAD", "REVERT_HEAD", "BISECT_LOG",
               "rebase-merge", "rebase-apply")


def git(root, *args):
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0")
    done = subprocess.run(["git", "-C", str(root), *args], env=env, capture_output=True,
                          encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL)
    return done.stdout.strip() if done.returncode == 0 else None


def secret(name):
    name = name.rsplit("/", 1)[-1].lower()
    return any(fnmatch(name, p) for p in SECRETS) and not any(fnmatch(name, p) for p in TEMPLATES)


def checkout_of(path):
    """The checkout that holds path, or None."""
    path = Path(os.path.abspath(path))
    return next((p for p in (path, *path.parents) if (p / ".git").exists()), None)


def git_dir(root):
    dot = root / ".git"
    if dot.is_dir():
        return dot
    return (root / dot.read_text(encoding="utf-8").partition("gitdir:")[2].strip()).resolve()


class Checkout:
    def __init__(self, root):
        self.root, self.dir = root, git_dir(root)
        marker = self.dir / "orchestra-claim"
        self.claim = marker.read_text(encoding="utf-8") if marker.is_file() else ""
        fields = dict(line.split("=", 1) for line in self.claim.splitlines() if "=" in line)
        self.session = fields.get("session", "").strip()
        self.number = fields.get("issue", "").rpartition("#")[2].strip()
        self.branch = fields.get("branch", "").strip() or f"orkester/issue-{self.number}"
        self.state_file = self.dir / "orchestra-hook.json"
        self.files = self.dir / "orchestra-hook-files"
        self.lock = self.dir / "orchestra-hook.lock"

    def load(self):
        try:
            state = json.loads(self.state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            state = {}
        return state if state.get("claim") == self.claim else {"claim": self.claim}

    def store(self, state):
        new = self.state_file.with_suffix(f".{os.getpid()}")
        new.write_text(json.dumps(state), encoding="utf-8")
        os.replace(new, self.state_file)

    def acquire(self, wait):
        """One hook at a time per checkout: parallel tool calls each start one.

        The system releases the lock when the process ends, also when it is killed."""
        handle, deadline = open(self.lock, "a+b"), time.time() + wait
        while True:
            try:
                if fcntl:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                else:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                return handle
            except OSError:
                if time.time() >= deadline:
                    handle.close()
                    return None
                time.sleep(0.2)

    def written_files(self):
        """New files from the file tools that Git neither tracks nor ignores: safe, withheld."""
        if not self.files.is_file():
            return [], []
        names = sorted(set(self.files.read_text(encoding="utf-8").splitlines()))
        new = git(self.root, "--literal-pathspecs", "ls-files", "-z", "--others",
                  "--exclude-standard", "--", *names) if names else ""
        new = [n for n in (new or "").split("\0") if n]
        return [n for n in new if not secret(n)], [n for n in new if secret(n)]

    def save(self, state):
        """Return (problem, text); text is None when there is nothing to tell."""
        root, branch = self.root, self.branch
        current = git(root, "symbolic-ref", "-q", "--short", "HEAD")
        if (not current or current in ("main", "master") or current.startswith("deliver-")
                or any((self.dir / n).exists() for n in IN_PROGRESS)):
            return False, None
        new, withheld = self.written_files()
        remote = f"refs/remotes/origin/{branch}"
        known = git(root, "rev-parse", "-q", "--verify", remote)
        changed = bool(new) or git(root, "status", "--porcelain", "--untracked-files=no") != ""
        if not changed and any(
                git(root, "merge-base", "--is-ancestor", "HEAD", ref) is not None
                for ref in (remote, "refs/remotes/origin/HEAD", "refs/remotes/origin/main",
                            "refs/remotes/origin/master")):
            return False, None
        staged = git(root, "diff", "--cached", "--name-only", "--diff-filter=A") or ""
        staged = [n for n in staged.splitlines() if secret(n)]
        if staged:
            return True, (f"Not saved: {', '.join(staged)} is staged and looks like a secret. "
                          "Unstage it, or commit it yourself if it is safe to publish.")

        listed = git(root, "ls-remote", "--heads", "origin", f"refs/heads/{branch}")
        if listed is None:
            return True, f"Not saved to {branch}: origin does not answer. The changes are only here."
        if not listed and (known or state.get("pushed") == branch):
            return True, (f"Not saved: {branch} has been deleted on origin, probably because "
                          f"issue {self.number} is closed. If it is open, run checkpoint.sh yourself.")
        if listed:
            git(root, "fetch", "-q", "--no-write-fetch-head", "origin",
                f"+refs/heads/{branch}:{remote}")
            if git(root, "merge-base", "--is-ancestor", remote, "HEAD") is None:
                who = git(root, "log", "-1", "--format=%(trailers:key=Orchestra-Session,"
                          "valueonly,separator=%x2C)", remote)
                if who == self.session:
                    return True, (f"Not saved: {branch} has commits from this session that "
                                  f"{current} lacks. Merge them, or name a delivery branch "
                                  f"deliver-{self.number}.")
                return True, (f"STOP: {who or 'somebody else'} has continued on {branch}. Reread "
                              f"the claim on issue {self.number} before you change anything more. "
                              "If it is no longer yours, follow 'The returning owner' in "
                              "COORDINATION.md.")

        env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
        done = subprocess.run(
            ["sh", str(CHECKPOINT), "--auto", "--branch", branch, "--", *new],
            cwd=root, env=env, capture_output=True, encoding="utf-8", errors="replace",
            stdin=subprocess.DEVNULL)
        if done.returncode:
            return True, f"Automatic save failed. {done.stderr.strip()[-600:]}"
        if "PUSHED" not in done.stdout:
            return False, None
        state["pushed"] = branch
        left = [line.partition("it: ")[2] for line in done.stdout.splitlines()
                if line.startswith("not included")]
        text = (f"Saved automatically to {branch}. Say what is done and what comes next with "
                "checkpoint.sh -m at your next step.")
        if left:
            more = f" and {len(left) - 10} more" if len(left) > 10 else ""
            text += (f" New files that are NOT saved: {', '.join(left[:10])}{more}. Name them to "
                     "checkpoint.sh if they belong to the work and hold no secrets.")
        return False, text


def relevant(event, project):
    """Map each checkout this event concerns to NAMED, INSIDE or EDITED."""
    cwd = Path(event.get("cwd") or project)
    tool = event.get("tool_input") or {}
    found, listed = {}, []
    for start in (project, cwd):
        for line in (git(start, "worktree", "list", "--porcelain") or "").splitlines():
            if line.startswith("worktree ") and Path(line[9:]) not in listed:
                listed.append(Path(line[9:]))
    if event.get("hook_event_name") != "PostToolUse":
        return {root: NAMED for root in listed if root.is_dir()}
    command = str(tool.get("command") or "")
    for root in listed:
        names = {str(root), root.as_posix()}
        for base in (project, cwd):
            if base in root.parents:
                names.add(root.relative_to(base).as_posix())
        # a whole path: workingtree/issue-5 is not in "cd workingtree/issue-57"
        if any(part.rstrip("/") == n or part.startswith(n + "/") for n in names
               for part in command.replace("=", " ").replace(";", " ").replace('"', " ")
               .replace("'", " ").replace(")", " ").split()):
            found[root] = NAMED
    here = checkout_of(cwd)
    if here:
        found[here] = INSIDE
    edited = tool.get("file_path") or tool.get("notebook_path")
    if edited and checkout_of(cwd / edited):
        found[checkout_of(cwd / edited)] = EDITED
    return found


def handle(event, minutes):
    now, name = time.time(), event.get("hook_event_name")
    me = event.get("session_id") or ""
    project = Path(os.environ.get("CLAUDE_PROJECT_DIR") or event.get("cwd") or ".").resolve()
    tell, warn = [], []
    for root, how in relevant(event, project).items():
        try:
            box = Checkout(root)
        except OSError:
            continue
        if not box.number.isdigit() or not box.session:
            continue
        if how == EDITED and event.get("tool_name") == "Write":
            path = os.path.realpath(Path(event.get("cwd") or project, event["tool_input"]["file_path"]))
            with open(box.files, "a", encoding="utf-8", newline="\n") as out:
                out.write(Path(path).relative_to(os.path.realpath(root)).as_posix() + "\n")
        lock = box.acquire(0 if name == "PostToolUse" else 10)
        if not lock:
            continue
        with lock:
            state = box.load()
            if name == "PostToolUse":
                if state.get("owner") != me:
                    if state.get("owner") and how != EDITED and now - state["seen"] < OWNER_LIMIT:
                        continue
                    # a command that only names the checkout can be reading another agent's
                    # work, unless it has just created the marker
                    marked = (box.dir / "orchestra-claim").stat().st_mtime
                    if how == NAMED and now - marked > NEW_MARKER:
                        continue
                    state.update(owner=me, tried=now)
                state["seen"] = now
            elif state.get("owner") != me:
                continue
            text = state.pop("pending", None) if name == "PostToolUse" else None
            if text:
                tell.append(text)
            due = name != "PostToolUse"
            if not due and now - state["tried"] >= minutes * 60:
                made = git(root, "log", "-1", "--format=%ct")
                due = not made or now - int(made) >= minutes * 60
            if due:
                state["tried"] = now
                problem, text = box.save(state)
                if text:
                    text = f"[{root.name}] {text}"
                repeated = problem and text == state.get("problem")
                state["problem"] = text if problem else None
                if text and not repeated:
                    if name == "PostToolUse":
                        tell.append(text)
                    else:  # the agent hears it after its next tool call
                        state["pending"] = text
                        if problem:
                            warn.append(text)
            box.store(state)
    if tell:
        return {"hookSpecificOutput": {"hookEventName": name, "additionalContext": "\n".join(tell)}}
    return {"systemMessage": "\n".join(warn)} if warn else None


def main():
    try:
        minutes = float(os.environ.get("ORCHESTRA_CHECKPOINT_MINUTES") or 10)
        event = json.loads(sys.stdin.buffer.read())
        answer = handle(event, minutes) if minutes > 0 else None
    except Exception as error:  # a broken hook must not disturb the work
        answer = {"systemMessage": f"checkpoint-hook.py failed: {type(error).__name__}: {error}"}
    if answer:
        print(json.dumps(answer))


if __name__ == "__main__":
    main()
