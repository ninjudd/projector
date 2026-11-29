"""The mechanical steps of a review: set up a head, follow a moved head, count
findings, run the repository's gate, and publish.

`review-pr` does its judgment in prose and its bookkeeping here, so the
checks a hand-built helper kept skipping run every time. Every SHA comes from
GitHub or the review's state file, never from an argument; the repository is
passed to `gh` explicitly, so a command runs from any directory; a comment is
posted as the reviewer with a token for that call alone, never by switching
the account the rest of the session uses; and every refusal raises
`ReviewError`, which exits non-zero with what to do about it.

Each model reviewing a pull request is a reviewer of its own, so its state lives
under its model key. Layout of the state directory:

    prs/<owner>/<repo>/<pr>/<model-key>/state.json         the review's state
    prs/<owner>/<repo>/<pr>/<model-key>/<sha>.lock         the lock a review holds from setup until publish
    prs/<owner>/<repo>/<pr>/<model-key>/review.json        the review publish is submitting
    prs/<owner>/<repo>/<pr>/.lock                          the mutex a lock is checked or cleared under
    worktrees/<owner>/<repo>/<pr>/<model-key>/<short-sha>  scratch worktrees, never inside the checkout
    loops/<id>/published.json                              a loop's record of the review ids it published
    loops/<id>/.lock                                       the mutex a record is written under

A review keeps one scratch worktree, its current head's: `setup` and `move` remove the worktrees of the
model's earlier heads of the pull request, `finish` removes the last, and `prune` sweeps what none of
them reached, such as the `worktrees/<owner>/<repo>/<pr>/<short-sha>` folders made before each model kept
its own.

`setup`, `census`, `settle`, `move`, `gate`, and `publish` touch the head's lock as they run, and so does
`project review interdiff` through `touch_head`, so the lock's modification time is the review's last sign
of progress, which the watch daemon reads to find a stalled review. The daemon hands a stalled or lapsed
review to another loop by clearing its lock, so `settle`, `move`, and `publish` refuse once the lock no
longer names their loop, and `publish` checks again before it writes the state and releases the lock.
"""

from __future__ import annotations

import hashlib
import json
import os
import posixpath
import re
import secrets
import shutil
import socket
import subprocess
import tempfile
import time
from collections import Counter
from contextlib import AbstractContextManager, suppress
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from importlib import resources
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import quote

from .core import ProjectorError, distribution_version, state_home
from .inbox import SESSION, locked, write_json
from .summary import TOKEN_LOGIN, repo_slug, token_login

FINDING_MARKER = "projector-finding"
# The mark that opens both the start comment and the review's signature line, as
# review-pr/SKILL.md § Label every review and finding writes it.
MARK = "📽️"
SHORT = 12
SHORT_SHA = re.compile(r"^[0-9a-f]{12}$")
STALE_AFTER = timedelta(days=1)
# Seconds between a running gate's touches of its lock, well inside the stall the watch daemon allows.
TOUCH_EVERY = 60
# A trailing bracketed variant of a model ID, such as the context window in `claude-opus-5-5[1m]`.
VARIANT = re.compile(r"\[[^\[\]]*\]$")


class ReviewError(ProjectorError):
    """A review step refused; its message says why and what to do."""

    exit_code = 1


class NotFound(ReviewError):
    pass


# GitHub and git

def run_gh(args: list[str], token: Optional[str] = None) -> str:
    """Run gh, with GH_TOKEN set for this call alone when `token` is given."""
    env = None
    if token is not None:
        env = dict(os.environ, GH_TOKEN=token)
    try:
        return subprocess.run(["gh", *args], check=True, capture_output=True, text=True, env=env).stdout
    except FileNotFoundError as exc:
        raise ReviewError("the gh CLI is not installed") from exc
    except subprocess.CalledProcessError as exc:
        detail = exc.stderr.strip()
        if "HTTP 404" in detail or "Could not resolve to a" in detail:
            raise NotFound(detail) from exc
        raise ReviewError(f"gh {' '.join(args)} failed: {detail}") from exc


def gh_json(args: list[str], token: Optional[str] = None):
    return json.loads(run_gh(args, token) or "null")


def git(*args: str) -> str:
    try:
        return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout.strip()
    except subprocess.CalledProcessError as exc:
        raise ReviewError(f"git {' '.join(args)} failed: {exc.stderr.strip()}") from exc


def checkout_root(path: Path) -> Path:
    try:
        return Path(git("-C", str(path), "rev-parse", "--show-toplevel")).resolve()
    except ReviewError as exc:
        raise ReviewError(f"{path} is not inside a Git checkout; run this in a checkout of the repository "
                          "or pass --checkout") from exc


def origin_repo(checkout: Path) -> str:
    """The repository origin names, read as configured: `remote get-url` applies a user's
    `insteadOf` rewrites, which can turn the GitHub URL into a mirror's."""
    try:
        repo = repo_slug(git("-C", str(checkout), "config", "--get", "remote.origin.url"))
    except ReviewError:
        repo = ""
    if not repo:
        raise ReviewError(f"{checkout} has no GitHub origin; review from a checkout whose origin is the repository")
    return repo


# Identity

def identity(model: str) -> str:
    """The reviewer a model ID names: the ID lowercased, without a trailing bracketed variant, so one
    model at another context window is the same reviewer."""
    return VARIANT.sub("", model.lower())


def model_key(model: str) -> str:
    """The folder a model's review state lives in: its identity, with every character but a letter, a
    digit, `.`, `_`, and `-` made `-`. Refuses an ID no folder can safely be made from."""
    key = re.sub(r"[^a-z0-9._-]", "-", identity(model))
    if not model or any(c.isspace() for c in model) or not key or key.startswith("."):
        raise ReviewError(f"--model {model!r} is not a usable model ID; pass the ID the host reports for this "
                          "session, such as claude-opus-5-5")
    return key


def authenticated_login() -> str:
    return token_login(lambda: run_gh(["api", "user", "--jq", ".login"]), ReviewError)


def reviewer_login(explicit: Optional[str], configured: Optional[str], operator: str) -> str:
    """The reviewer: explicit input, then review.username, then the authenticated user."""
    for login in (explicit, configured):
        if login:
            return login
    return operator


def reviewer_token(login: str) -> str:
    """A token for the reviewer, for one call; the session's active account is left alone. Where `gh` stores no
    login for the reviewer, as on a CI runner whose token comes from GH_TOKEN, the reviewer can still be the
    account the active token acts as, and then that token is the one to use."""
    try:
        token = run_gh(["auth", "token", "--user", login]).strip()
    except ReviewError as exc:
        if authenticated_login().lower() != login.lower():
            raise ReviewError(f"no gh login for the reviewer {login}; run `gh auth login` for that account") from exc
        token = run_gh(["auth", "token"]).strip()
    if not token:
        raise ReviewError(f"no gh login for the reviewer {login}; run `gh auth login` for that account")
    return token


# Trust

def trusted_head(repo: str, pr: dict, operator: str) -> tuple[bool, str]:
    """Whether the head's code may run, by review-pr § Run a head's code only when the
    head is trusted, and why not when it may not."""
    head_repo = ((pr.get("head") or {}).get("repo") or {}).get("full_name")
    if head_repo != repo:
        return False, f"its head is in {head_repo or 'a deleted fork'}, not {repo}"
    permissions: dict[str, bool] = {}

    def trusted(login: str) -> bool:
        if not login:
            return False
        if login == operator:
            return True
        if login.endswith("[bot]"):
            return False
        if login not in permissions:
            try:
                level = run_gh(["api", f"repos/{repo}/collaborators/{login}/permission",
                                "--jq", ".permission"]).strip()
            except ReviewError:
                level = ""
            permissions[login] = level in ("admin", "maintain", "write")
        return permissions[login]

    author = (pr.get("user") or {}).get("login") or ""
    if not trusted(author):
        return False, f"its author {author or '(unknown)'} has no write access to {repo}"
    number = pr["number"]
    try:
        authors = run_gh(["api", "--paginate", f"repos/{repo}/pulls/{number}/commits",
                          "--jq", '.[] | (.author.login // "")']).splitlines()
    except ReviewError:
        return False, "its commits could not be read"
    for login in authors:
        if not trusted(login.strip()):
            return False, f"a commit names {login.strip() or 'no GitHub user'} as its author"
    return True, ""


# State

def state_dir(explicit: Optional[Path] = None, environ: Optional[dict] = None) -> Path:
    if explicit is not None:
        return explicit
    return state_home(environ) / "reviews"


@dataclass
class Paths:
    """Where one model's review of one pull request keeps its state, locks, and worktrees."""

    root: Path
    repo: str
    number: int
    model: str

    @property
    def key(self) -> str:
        return model_key(self.model)

    @property
    def folder(self) -> Path:
        return self.root / "prs" / self.repo / str(self.number) / self.key

    @property
    def state(self) -> Path:
        return self.folder / "state.json"

    @property
    def request(self) -> Path:
        return self.folder / "review.json"

    def lock(self, sha: str) -> Path:
        return self.folder / f"{sha}.lock"

    def locks(self) -> list[Path]:
        return sorted(self.folder.glob("*.lock")) if self.folder.is_dir() else []

    @property
    def worktrees(self) -> Path:
        return self.root / "worktrees" / self.repo / str(self.number) / self.key

    def worktree(self, sha: str) -> Path:
        return self.worktrees / sha[:SHORT]


def loop_record(root: Path, loop: str) -> Path:
    return root / "loops" / loop / "published.json"


def ensure_loop(root: Path, loop: Optional[str]) -> None:
    if loop is None:
        return
    record = loop_record(root, loop)
    with locked(record.parent):
        if not record.exists():
            write_json(record, [])


def stored_state(paths: Paths) -> Optional[dict]:
    """The state in the model's folder, refused when it is another model's that shares the folder."""
    if not paths.state.is_file():
        return None
    state = json.loads(paths.state.read_text(encoding="utf-8"))
    if state.get("identity") != identity(paths.model):
        raise ReviewError(f"the review state in {paths.folder} is model {state.get('model')}'s, and model "
                          f"{paths.model} shares its folder; finish that review first with `project review finish "
                          f"{paths.number} --repo {paths.repo} --model {state.get('model')}`")
    return state


def read_state(paths: Paths) -> dict:
    state = stored_state(paths)
    if state is None:
        raise ReviewError(f"no review of {paths.repo}#{paths.number} by model {paths.model} is set up here; "
                          f"run `project review setup {paths.number} --model {paths.model}`")
    return state


def write_state(paths: Paths, state: dict) -> None:
    paths.folder.mkdir(parents=True, exist_ok=True)
    tmp = paths.state.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    tmp.replace(paths.state)


def now() -> datetime:
    return datetime.now(timezone.utc)


def parse_time(text: str) -> datetime:
    """A time as GitHub gives it, such as `2026-09-27T01:02:03Z`, in UTC."""
    at = datetime.fromisoformat(text.replace("Z", "+00:00"))
    return at if at.tzinfo is not None else at.replace(tzinfo=timezone.utc)


def lock_age(lock: Path) -> timedelta:
    try:
        taken = datetime.fromisoformat(json.loads(lock.read_text(encoding="utf-8"))["taken_at"])
    except (OSError, ValueError, KeyError, TypeError):
        taken = datetime.fromtimestamp(lock.stat().st_mtime, timezone.utc)
    return now() - taken


def take_lock(paths: Paths, sha: str, loop: Optional[str]) -> Path:
    """Claim the review of this pull request at this head until publish finishes.

    A lock older than a day is stale and cleared; any other refuses the second instance."""
    lock = paths.lock(sha)
    lock.parent.mkdir(parents=True, exist_ok=True)
    if lock.exists() and lock_age(lock) > STALE_AFTER:
        lock.unlink(missing_ok=True)
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError as exc:
        holder = ""
        try:
            held = json.loads(lock.read_text(encoding="utf-8"))
            holder = f" (taken by loop {held.get('loop') or '-'} on {held.get('host')} at {held.get('taken_at')})"
        except (OSError, ValueError):
            pass
        raise ReviewError(
            f"another review of {paths.repo}#{paths.number} at {sha[:7]} by model {paths.model} holds its "
            f"lock{holder}; let it finish, or run `project review release {paths.number} --model {paths.model}` "
            "if no review is running"
        ) from exc
    with os.fdopen(fd, "w") as handle:
        json.dump({"sha": sha, "host": socket.gethostname(), "loop": loop, "pid": os.getpid(),
                   "taken_at": now().isoformat()}, handle)
        handle.write("\n")
    return lock


def release(paths: Paths) -> list[Path]:
    """Clear every lock this model's reviews of the pull request hold; returns what was cleared."""
    released = paths.locks()
    for lock in released:
        lock.unlink(missing_ok=True)
    return released


@dataclass
class ReviewLock:
    """A review's lock as the watch daemon reads it: the head it holds, the loop it names, and when a review
    command last touched it."""

    path: Path
    repo: str
    number: int
    model_key: str
    sha: str
    loop: Optional[str]
    modified: float


def read_lock(path: Path) -> Optional[ReviewLock]:
    """The lock at `path`, `prs/<owner>/<repo>/<pr>/<model-key>/<sha>.lock`, or None when it is gone. A lock that
    does not parse, as one read while `take_lock` writes it, names no loop."""
    try:
        text = path.read_text(encoding="utf-8")
        modified = path.stat().st_mtime
    except FileNotFoundError:
        return None
    try:
        held = json.loads(text)
    except ValueError:
        held = None
    loop = held.get("loop") if isinstance(held, dict) else None
    folder = path.parent
    return ReviewLock(path, f"{folder.parents[2].name}/{folder.parents[1].name}", int(folder.parent.name),
                      folder.name, path.stem, loop if isinstance(loop, str) else None, modified)


def touch(lock: Path) -> None:
    with suppress(FileNotFoundError):
        os.utime(lock)


def touch_head(paths: Paths, state: dict, loop: Optional[str]) -> None:
    """Touch the lock on the state's head while it names `loop`, or the state's loop when `loop` is None, as a
    command that refuses nothing over the lock does, so it keeps no other loop's review alive."""
    lock = read_lock(paths.lock(state["sha"]))
    if lock is not None and lock.loop == (loop if loop is not None else state.get("loop")):
        touch(lock.path)


def review_mutex(folder: Path) -> AbstractContextManager[None]:
    """The inbox's lock on the pull request's folder, held to check a model's review lock before a write and to
    clear one. It sits above the models' folders, where a `.lock` would match the `*.lock` that finds heads."""
    return locked(folder.parent)


def loop_name(loop: Optional[str]) -> str:
    return f"loop {loop}" if loop else "no loop"


def check_lock(paths: Paths, sha: str, loop: Optional[str], submitted: Optional[int] = None) -> Optional[ReviewLock]:
    """The lock on `sha`, touched so that its modification time shows the review making progress, or None when a
    review run outside a loop holds none. Refuses when the lock names another loop than `loop`, or is gone from a
    loop's review: the watch daemon handed the review over, and its state and lock are the new owner's. Call it
    under `review_mutex`, which `clear_lock` holds too, and pass the review a `publish` already `submitted`."""
    lock = read_lock(paths.lock(sha))
    if lock is None and loop is None:
        return None
    if lock is None or lock.loop != loop:
        why = ("its lock is gone" if lock is None
               else f"its lock names {loop_name(lock.loop)}, and this command runs in {loop_name(loop)}")
        after = f" after review {submitted} was submitted" if submitted is not None else ""
        raise ReviewError(f"the review of {paths.repo}#{paths.number} at {sha[:7]} by model {paths.model} was handed "
                          f"over to another loop{after}: {why}; stop and report this rather than running "
                          "`project review setup` again")
    touch(lock.path)
    return lock


def fence(paths: Paths, sha: str, loop: Optional[str]) -> Optional[ReviewLock]:
    """`check_lock` under `review_mutex`, as `settle`, `move`, and `publish` run it first."""
    with review_mutex(paths.folder):
        return check_lock(paths, sha, loop)


def review_locks(repo: str, number: int, root: Optional[Path] = None) -> list[ReviewLock]:
    """Every review lock on this machine for the pull request, across models. `repo` matches without regard to
    case, as the watch daemon's subscriptions do, and each lock names the repository as its folder spells it."""
    prs = (state_dir() if root is None else root) / "prs"
    locks = []
    for folder in sorted(prs.glob(f"*/*/{number}")) if prs.is_dir() else []:
        if f"{folder.parents[1].name}/{folder.parent.name}".lower() != repo.lower():
            continue
        for path in sorted(folder.glob("*/*.lock")):
            lock = read_lock(path)
            if lock is not None:
                locks.append(lock)
    return locks


def clear_lock(lock: ReviewLock) -> None:
    """Remove the lock, as the watch daemon does to hand a review over; a lock already gone is fine, and so is one
    another loop took since it was read, which stays. A `publish` checking the lock under `review_mutex` either
    finishes its writes first or finds the lock gone."""
    with review_mutex(lock.path.parent):
        found = read_lock(lock.path)
        if found is not None and found.loop == lock.loop:
            lock.path.unlink(missing_ok=True)


def copy_published(source_loop: str, target_loop: str, repo: str, number: int,
                   root: Optional[Path] = None) -> int:
    """Copy the pull request's entries from one loop's record into another's, skipping any review_id already
    there, under projector.inbox.locked on each record's folder. Returns how many entries it copied.

    The target keeps its entries in the order they were published, because `incremental_rules` reads the
    pull request's last entry as its newest."""
    root = state_dir() if root is None else root
    source, target = loop_record(root, source_loop), loop_record(root, target_loop)
    if not source.is_file():
        return 0
    with locked(source.parent):
        entries = [entry for entry in read_record(root, source_loop)
                   if (entry.get("repo") or "").lower() == repo.lower() and entry.get("number") == number]
    if not entries:
        return 0
    with locked(target.parent):
        record = read_record(root, target_loop)
        known = {entry.get("review_id") for entry in record}
        copied = [entry for entry in entries if entry.get("review_id") not in known]
        if copied:
            write_json(target, sorted(record + copied, key=lambda entry: entry.get("published_at") or ""))
    return len(copied)


def gate(paths: Paths, command: Optional[str], checks: tuple[str, ...] = (), output_to_stderr: bool = False,
         loop: Optional[str] = None) -> dict:
    """Run the repository's gate on the review's head: the `review.gate` command, then the CI checks named in
    `review.gate_checks`.

    The command runs the head's code, so it runs only on a head the state file
    records as trusted. Without `checks`, trust is checked first, so an
    untrusted head is refused whether or not a command is configured and no
    refusal points the review at the head's code. Reading CI runs nothing on
    this machine, so with `checks` an untrusted head skips the command and
    still gets CI's result. The command gets the worktree and the merge base
    as `$1` and `$2` and as `PROJECTOR_WORKTREE` and `PROJECTOR_BASE`. Its
    output passes through, its standard output going to this process's
    standard error instead when `output_to_stderr` is set, so a caller printing
    JSON keeps standard output for that alone. A failing command decides the
    gate with its own status. Otherwise `await_checks` decides it: 0 when every
    check passed, 1 when one failed, and `NO_EVIDENCE` when CI gave no
    evidence, with the reason in the record. The record is written to the state
    file and returned. A gate can run for many minutes, so it touches the
    head's lock as it starts, every `TOUCH_EVERY` seconds while it runs, and as
    it ends, as `touch_head` does for `loop`.
    """
    state = read_state(paths)
    touch_head(paths, state, loop)
    trusted = bool(state.get("trusted"))
    if not trusted and not checks:
        raise ReviewError(f"the head {state['sha'][:7]} of {state['repo']}#{paths.number} is untrusted "
                          f"({state.get('untrusted_because') or 'no reason recorded'}), so its code does not "
                          "run; review it by reading")
    if not command and not checks:
        raise ReviewError("review.gate is not set in .projector.toml, so there is nothing to run; run the "
                          "repository's checks as review-pr describes")
    worktree = Path(state["worktree"])
    record: dict = {"command": None, "exit_code": 0, "sha": state["sha"], "ran_at": now().isoformat(),
                    "source": "local"}

    def touching() -> None:
        touch_head(paths, state, loop)

    if command and trusted:
        environ = dict(os.environ, PROJECTOR_WORKTREE=str(worktree), PROJECTOR_BASE=state["base"])
        process = subprocess.Popen(["sh", "-c", command, "sh", str(worktree), state["base"]],
                                   cwd=worktree, env=environ, stdout=2 if output_to_stderr else None)
        record.update(command=command, exit_code=wait_touching(process, touching))
    if checks and record["exit_code"] == 0:
        record.update(await_checks(state["repo"], state["sha"], state["base"], worktree, checks, touching),
                      source="ci")
    state["gate"] = record
    write_state(paths, state)
    touch_head(paths, state, loop)
    return record


# A gate's exit when CI gave no evidence about the head, as `sysexits.h` names a failure worth retrying.
NO_EVIDENCE = 75
# How long a gate waits for CI, how often it looks, and how long a head may go without any workflow run.
CI_WAIT = 30 * 60
CI_POLL = 20
CI_START = 2 * 60
# The workflow run statuses that say a run is still coming, and the check conclusions that are a test failure.
COMING = frozenset({"queued", "in_progress", "requested", "waiting", "pending"})
FAILED = frozenset({"failure", "timed_out"})
USES = re.compile(r"""^\s*(?:-\s*)?uses:\s*["']?([^"'\s#]+)""")


class NoEvidence(Exception):
    """CI's result says nothing about the head's code; the message says why."""


def parse_checks(text: Optional[str]) -> tuple[str, ...]:
    """The check names in `review.gate_checks`, separated by commas."""
    return tuple(name.strip() for name in (text or "").split(",") if name.strip())


def await_checks(repo: str, sha: str, base: str, worktree: Path, names: tuple[str, ...],
                 touching: Callable[[], None]) -> dict:
    """Wait for the GitHub Actions runs of the checks `names` on `sha`, and return the gate record's
    `exit_code`, `checks`, and, when CI gave no evidence, `reason`.

    It looks every `CI_POLL` seconds for up to `CI_WAIT`. Once a check has a
    run, the files that decided the run (`check_files`) must be unchanged
    since `base`, or the head vouched for itself and CI gives no evidence.
    While a check has no run, the head's workflow runs say whether one is
    coming: none still queued or running, or none at all after `CI_START`,
    means none is, and the wait ends there. A call to GitHub or Git that
    fails gives no evidence too, with its error as the reason."""
    started = time.monotonic()
    changed: Optional[set[str]] = None
    vetted: set[str] = set()
    runs: dict[str, list[dict]] = {}

    def result(exit_code: int, reason: Optional[str] = None) -> dict:
        found = {"exit_code": exit_code, "checks": [summarize_check(name, runs.get(name) or []) for name in names]}
        if reason:
            found["reason"] = reason
        return found

    while True:
        try:
            runs = ci_checks(repo, sha, names)
            for name in names:
                if runs[name] and name not in vetted:
                    if changed is None:
                        changed = set(git("-C", str(worktree), "diff", "--name-only", base, sha).splitlines())
                    touched = sorted(set().union(*(check_files(repo, worktree, sha, run) for run in runs[name]))
                                     & changed)
                    if touched:
                        raise NoEvidence(f"the head changed {touched[0]}, which decides what {name} runs, so its "
                                         "result is not evidence about the head's code")
                    vetted.add(name)
            pending = [name for name in names if not runs[name] or any(r["status"] != "completed" for r in runs[name])]
            if not pending:
                conclusions = {r.get("conclusion") for name in names for r in runs[name]}
                if conclusions & FAILED:
                    return result(1)
                if conclusions != {"success"}:
                    others = ", ".join(sorted(c or "none" for c in conclusions - {"success"}))
                    raise NoEvidence(f"a named check concluded {others}, which says nothing about the code")
                return result(0)
            if any(not runs[name] for name in pending):
                coming(repo, sha, [name for name in pending if not runs[name]], time.monotonic() - started)
            if time.monotonic() - started >= CI_WAIT:
                raise NoEvidence(f"{', '.join(pending)} had no completed run within {CI_WAIT // 60} minutes")
        except NoEvidence as exc:
            return result(NO_EVIDENCE, str(exc))
        except ReviewError as exc:
            # A failed call to GitHub or Git says nothing about the head's code, so it is not a failing check.
            return result(NO_EVIDENCE, f"reading CI failed: {exc}")
        touching()
        time.sleep(CI_POLL)


def ci_checks(repo: str, sha: str, names: tuple[str, ...]) -> dict[str, list[dict]]:
    """The latest GitHub Actions check runs of each name on `sha`, read one name at a time so no run of a named
    check falls beyond a page of the commit's other runs."""
    found = {}
    for name in names:
        listing = gh_json(["api", f"repos/{repo}/commits/{sha}/check-runs?filter=latest&check_name={quote(name)}"])
        found[name] = [run for run in (listing or {}).get("check_runs") or []
                       if (run.get("app") or {}).get("slug") == "github-actions"]
    return found


def coming(repo: str, sha: str, missing: list[str], waited: float) -> None:
    """Raise `NoEvidence` when no run of the checks `missing` can still come: when every workflow run on the
    head has finished, waits for a maintainer's approval, or none has started `CI_START` seconds in."""
    listing = gh_json(["api", f"repos/{repo}/actions/runs?head_sha={sha}&per_page=100"])
    workflow_runs = (listing or {}).get("workflow_runs") or []
    if any(run.get("status") in COMING for run in workflow_runs):
        return
    names = ", ".join(missing)
    waiting = next((run for run in workflow_runs if "action_required" in (run.get("status"), run.get("conclusion"))),
                   None)
    if waiting:
        raise NoEvidence(f"no run of {names} is coming: the workflow run {waiting.get('html_url') or waiting.get('id')} "
                         "waits for a maintainer to approve it")
    if workflow_runs:
        raise NoEvidence(f"no run of {names} is coming: every workflow run on the head finished without it, as a "
                         "renamed job, a paths filter, or a name review.gate_checks does not match leaves it")
    if waited >= CI_START:
        raise NoEvidence(f"no workflow run started on the head within {CI_START // 60} minutes")


def summarize_check(name: str, runs: list[dict]) -> dict:
    """A named check as the gate record lists it: the conclusion that decides it, `None` while a run is
    unfinished, and the URL of the run that decided it."""
    deciding = next((r for r in runs if r.get("status") != "completed"), None) \
        or next((r for r in runs if r.get("conclusion") in FAILED), None) \
        or next((r for r in runs if r.get("conclusion") != "success"), None) \
        or (runs[0] if runs else None)
    if deciding is None:
        return {"name": name, "conclusion": None, "url": None}
    return {"name": name, "conclusion": deciding.get("conclusion") if deciding.get("status") == "completed" else None,
            "url": deciding.get("html_url")}


def check_files(repo: str, worktree: Path, sha: str, run: dict) -> set[str]:
    """The files at `sha` that decided what the check run `run` did: the workflow file GitHub records for its
    check suite, and every reusable workflow and local action that file reaches through a `uses: ./` line.

    It reads lines, not YAML, so a `uses:` line in a comment or a string only adds files. Wherever it cannot
    tell which files decided the run, it raises `NoEvidence`, so a mistake costs a local gate, never a false
    pass."""
    suite = (run.get("check_suite") or {}).get("id")
    listing = gh_json(["api", f"repos/{repo}/actions/runs?check_suite_id={suite}"]) if suite else None
    workflow = next((r.get("path") for r in (listing or {}).get("workflow_runs") or [] if r.get("path")), None)
    if not workflow:
        raise NoEvidence(f"no workflow run matches the check suite of {run.get('name')}, so the files that "
                         "decided it are unknown")
    files: set[str] = set()
    queue = [workflow]
    while queue:
        path = queue.pop()
        if path in files:
            continue
        files.add(path)
        try:
            text = git("-C", str(worktree), "show", f"{sha}:{path}")
        except ReviewError as exc:
            raise NoEvidence(f"{path}, which decides what {run.get('name')} runs, cannot be read at the head") from exc
        for line in text.splitlines():
            match = USES.match(line)
            if not match:
                continue
            value = match.group(1)
            if "${{" in value:
                raise NoEvidence(f"{path} names a step with an expression, `uses: {value}`, so the files that "
                                 f"decide {run.get('name')} are unknown")
            if not value.startswith("./"):
                continue
            # `./` names the action at the repository's root, whose files are the whole repository.
            target = posixpath.normpath(value[2:] or ".")
            if target.startswith(".."):
                raise NoEvidence(f"{path} uses {value}, which reaches outside the repository, so the files that "
                                 f"decide {run.get('name')} are unknown")
            if target.endswith((".yml", ".yaml")):
                queue.append(target)
                continue
            prefix = "" if target == "." else f"{target}/"
            try:
                listed = git("-C", str(worktree), "ls-tree", "-r", "--name-only", sha, "--", target).splitlines()
            except ReviewError as exc:
                raise NoEvidence(f"{path} uses the local action {value}, which cannot be listed at the head") from exc
            action = next((name for name in (f"{prefix}action.yml", f"{prefix}action.yaml") if name in listed), None)
            if action is None:
                raise NoEvidence(f"{path} uses the local action {value}, which has no action.yml at the head")
            files.update(name for name in listed if name != action)
            queue.append(action)
    return files


def wait_touching(process: subprocess.Popen, touching: Callable[[], None]) -> int:
    """Wait for `process`, calling `touching` every `TOUCH_EVERY` seconds while it runs, and kill it when the wait
    is interrupted, as `subprocess.run` does."""
    try:
        while True:
            try:
                return process.wait(timeout=TOUCH_EVERY)
            except subprocess.TimeoutExpired:
                touching()
    except BaseException:
        process.kill()
        process.wait()
        raise


# The pull request

def read_pull_request(repo: str, number: int) -> dict:
    """The pull request as GitHub's REST API gives it, open or not, or a refusal when it cannot be read."""
    try:
        return gh_json(["api", f"repos/{repo}/pulls/{number}"])
    except NotFound as exc:
        raise ReviewError(f"{repo}#{number} does not exist or is not visible to this account") from exc


def pull_request(repo: str, number: int) -> dict:
    """The open pull request, or a refusal saying why it cannot be reviewed."""
    pr = read_pull_request(repo, number)
    if pr.get("state") != "open":
        raise ReviewError(f"{repo}#{number} is {pr.get('state') or 'not open'}; only an open pull request is reviewed")
    return pr


def fetch(checkout: Path, ref: str) -> str:
    """Fetch `ref` from origin and return the commit it names, read from a ref this call alone writes and
    then deletes. `FETCH_HEAD` is shared by every fetch in the checkout, so another review's fetch, or a
    summary publish's, can rewrite it between this fetch and the read. The fetch leaves `FETCH_HEAD` to
    the operator's own fetches."""
    local = f"refs/projector/review-fetch/{os.getpid()}-{secrets.token_hex(4)}"
    git("-C", str(checkout), "fetch", "--quiet", "--no-tags", "--no-write-fetch-head", "origin", f"+{ref}:{local}")
    try:
        return git("-C", str(checkout), "rev-parse", "--verify", f"{local}^{{commit}}")
    finally:
        with suppress(ReviewError):
            git("-C", str(checkout), "update-ref", "-d", local)


def head_ref(repo: str, pr: dict) -> str:
    """The ref origin holds the pull request's head under: its branch when the head is in `repo`, and
    `refs/pull/<n>/head` when it is in a fork, whose branch origin does not have."""
    same = ((pr["head"].get("repo") or {}).get("full_name")) == repo
    return f"refs/heads/{pr['head']['ref']}" if same else f"refs/pull/{pr['number']}/head"


def fetch_head(checkout: Path, repo: str, pr: dict) -> str:
    """Fetch the head — its branch in this repository, or `pull/<n>/head` from a fork — and
    the base into the checkout, verify the head, and return the merge base."""
    sha = pr["head"]["sha"]
    fetched = fetch(checkout, head_ref(repo, pr))
    if fetched != sha:
        raise ReviewError(f"the head moved to {fetched[:7]} while it was fetched; run the command again")
    fetch(checkout, f"refs/heads/{pr['base']['ref']}")
    return git("-C", str(checkout), "merge-base", sha, pr["base"]["sha"])


def add_worktree(checkout: Path, path: Path, sha: str) -> None:
    if path.exists():
        git("-C", str(checkout), "worktree", "remove", "--force", str(path))
    path.parent.mkdir(parents=True, exist_ok=True)
    git("-C", str(checkout), "worktree", "add", "--quiet", "--detach", str(path), sha)
    head = git("-C", str(path), "rev-parse", "HEAD")
    if head != sha:
        raise ReviewError(f"the scratch worktree {path} is at {head[:7]}, not {sha[:7]}; run the command again, "
                          "which replaces the worktree")


def worktree_on_branch(checkout: Path, branch: str) -> Optional[Path]:
    """The worktree of the checkout's repository that has `branch` checked out, or None when none has. A
    worktree whose folder is gone has nothing checked out. Git marks such a worktree prunable only when it
    is unlocked, so the folder itself is checked."""
    listed = git("-C", str(checkout), "worktree", "list", "--porcelain", "-z")
    for record in listed.split("\0\0"):
        fields = record.strip("\0").split("\0")
        if f"branch refs/heads/{branch}" in fields:
            path = Path(fields[0].removeprefix("worktree "))
            if path.is_dir():
                return path
    return None


# Start comments

# The Projector version a review names when no distribution is installed, as on a CI runner, where the action runs
# Projector from its source and sets this from the source's plugin manifest.
PRODUCER_VERSION = "PROJECTOR_VERSION"


def producer_version() -> str:
    """The Projector version a review names: the one the CI action states, or the installed distribution's."""
    return os.environ.get(PRODUCER_VERSION, "").strip() or distribution_version()


def live_effort() -> str:
    """The reasoning effort the host reports for this session, or "" when it reports none.

    Claude Code sets CLAUDE_EFFORT for the Bash tool and keeps it current through
    a mid-session /effort change; a host that reports nothing, such as Codex or a
    model without effort support, leaves the label out rather than have it guessed.
    """
    return os.environ.get("CLAUDE_EFFORT", "").strip()


def producer_segments(version: str, model: str, effort: str) -> str:
    """What produced the review, as its start comment and signature line both name it."""
    return f"`{version}` · model `{model}` · " + (f"effort `{effort}` · " if effort else "")


def start_comment(model: str, sha: str, moved_from: Optional[str] = None) -> str:
    lines = [f"{MARK} **Projector review started** · "
             f"{producer_segments(producer_version(), model, live_effort())}reviewing `{sha[:7]}`", ""]
    if moved_from:
        lines += [f"The head moved from `{moved_from[:7]}` to `{sha[:7]}`; this review is being updated "
                  "for the new changes.", ""]
    lines.append(f"<!-- projector-start v=1 sha={sha} model={model} -->")
    return "\n".join(lines) + "\n"


START_MARKER = re.compile(r"^<!-- projector-start v=1 sha=([0-9a-f]{40})(?: model=(\S+))? -->$", re.M)
# The model a start comment's first line names, for a comment whose marker names none.
START_MODEL = re.compile(r"· model `([^`\n]+)` ·")


def start_comments(repo: str, number: int, reviewer: str) -> list[dict]:
    """The reviewer's start comments on the pull request, from every page, each with its `id`, `url`, the
    `sha` and `model` it names, and when it was created and last edited."""
    rows = run_gh(["api", "--paginate", f"repos/{repo}/issues/{number}/comments",
                   "--jq", '.[] | select(.body // "" | contains("projector-start")) '
                           '| {id, url: .html_url, login: .user.login, body, created_at, updated_at} '
                           '| @json']).splitlines()
    comments = []
    for row in filter(str.strip, rows):
        comment = json.loads(row)
        marker = START_MARKER.search(comment.get("body") or "")
        named = START_MODEL.search(comment.get("body") or "")
        model = (marker and marker.group(2)) or (named and named.group(1))
        if (comment.get("login") or "").lower() != reviewer.lower() or not marker or not model:
            continue
        comments.append({"id": comment["id"], "url": comment.get("url"), "sha": marker.group(1), "model": model,
                         "created_at": comment["created_at"],
                         "updated_at": comment.get("updated_at") or comment["created_at"]})
    return comments


def is_live(comment: dict, reviews: list[dict], at: datetime) -> bool:
    """Whether a start comment still means a review in progress at `at`: not once its model has a verdict
    among `reviews` on the comment's head submitted since the comment was created, nor once a day has
    passed since it was last edited, the age at which a lock is stale."""
    if at - parse_time(comment["updated_at"]) > STALE_AFTER:
        return False
    created, model = parse_time(comment["created_at"]), identity(comment["model"])
    for review in reviews:
        marker = verdict_marker(review.get("body") or "")
        if (marker is not None and marker.sha == comment["sha"] and identity(marker.model) == model
                and review.get("at") and parse_time(review["at"]) >= created):
            return False
    return True


# Draft state

def set_draft(repo: str, number: int, draft: bool) -> dict:
    """`review hold` with `draft`, and `review ready` without it: convert the operator's own pull request to a
    draft, or mark it ready for review, then read the state back. Draft means its author is still working on
    it, and only the author's draft state is theirs to move, so both refuse a pull request someone else wrote."""
    pr = read_pull_request(repo, number)
    if pr.get("state") != "open":
        raise ReviewError(f"{repo}#{number} is {pr.get('state') or 'not open'}; only an open pull request has a "
                          "draft state to move")
    author = (pr.get("user") or {}).get("login") or ""
    login = authenticated_login()
    if login.lower() != author.lower():
        raise ReviewError(f"gh is signed in as {login}, and {repo}#{number} is {author or 'nobody'}'s; only the "
                          "pull request's author moves its draft state")
    changed = bool(pr.get("draft")) != draft
    if changed:
        run_gh(["pr", "ready", str(number), "--repo", repo, *(["--undo"] if draft else [])])
        after = gh_json(["api", f"repos/{repo}/pulls/{number}"]) or {}
        if bool(after.get("draft")) != draft:
            undo = " --undo" if draft else ""
            raise ReviewError(f"{repo}#{number} is still {'ready' if draft else 'a draft'} after `gh pr ready{undo}`; "
                              f"run `gh pr ready {number} --repo {repo}{undo}` and check it")
        # GitHub can show a just-pushed head only seconds after the push, so name the head this later read sees.
        pr = after if after.get("head") else pr
    return {"repo": repo, "number": number, "head": pr["head"]["sha"], "draft": draft, "changed": changed}


def draft_lines(result: dict) -> list[str]:
    """`review hold` and `review ready` without --json: the pull request's draft state, and whether it moved."""
    where, head = f"{result['repo']}#{result['number']}", result["head"][:7]
    if result["draft"]:
        return [f"converted {where} to a draft at {head}" if result["changed"]
                else f"{where} is already a draft at {head}"]
    return [f"marked {where} ready for review at {head}" if result["changed"]
            else f"{where} is already ready for review at {head}"]


# Sign-off: the labels and the commit status

# The labels and the status context that show a pull request's reviews, as
# docs/projects/review-on-ready/readme.md § 2.3 describes them.
CLEAN_LABEL = "clean"
REVIEWING_LABEL = "reviewing"
# Each label takes the color the panel draws its state in on Claude Code's dark themes: `success`'s green for
# `clean`, and Claude's orange for `reviewing`, which the light themes share.
LABELS = {CLEAN_LABEL: ("4eba65", "Projector's newest review of the current head is clean"),
          REVIEWING_LABEL: ("d77757", "A Projector review of this pull request is in progress")}
# The colors an earlier release created each label with. `sync_labels` moves a label that still has one, and
# Projector's description, to the current color, since nobody chose it; any other label is the repository's own.
FORMER_LABEL_COLORS = {CLEAN_LABEL: ("0e8a16",), REVIEWING_LABEL: ("fbca04",)}
REVIEW_CONTEXT = "projector/review"


def sign_off(head: str, reviews: list[dict], open_threads: int) -> dict:
    """Whether `head` is signed off: the newest counted Projector verdict on it, from any model, is clean, and no
    Projector finding thread is open. `reviews` are counted reviews as `verdicts` gives them. Gives the
    `newest` verdict, each account's and model's newest in `models`, `open_threads`, and `signed_off`."""
    models = newest_verdicts(head, reviews)
    newest = models[0] if models else None
    return {"newest": newest, "models": models, "open_threads": open_threads,
            "signed_off": newest is not None and newest["verdict"] == "clean" and not open_threads}


def head_sign_off(repo: str, number: int, reviewer: str, sha: str, pr: dict, also: tuple[str, ...] = (),
                  posted: Optional[dict] = None) -> tuple[dict, list[dict]]:
    """Whether `sha` is signed off, as `sign_off` decides from every counted verdict on the pull request `pr`
    and its finding threads open now, with the verdicts it counted. A review `posted` counts as given, whether
    or not the listing shows it yet."""
    counted = [r for r in verdicts(repo, number, reviewer, repo_visibility(pr), also)
               if posted is None or r.get("id") != posted["id"]]
    if posted is not None:
        counted.append(posted)
    return sign_off(sha, counted, census(repo, number)["open"]), counted


def label_names(pr: dict) -> set[str]:
    """The labels on `pr`, a pull request as GitHub's REST API gives it, lowercased, as GitHub matches them."""
    return {(label.get("name") or "").lower() for label in pr.get("labels") or []}


def sync_labels(repo: str) -> list[str]:
    """Create each of Projector's labels that `repo` lacks, and give each that still has a color an earlier
    release created it with, and Projector's description, the current color. A label with any other color or
    description is the repository's own and stays as it is. Gives a line for each change."""
    found = {}
    for line in run_gh(["api", "--paginate", f"repos/{repo}/labels?per_page=100", "--jq",
                        ".[] | {name, color, description}"]).splitlines():
        if line.strip():
            label = json.loads(line)
            found[(label.get("name") or "").lower()] = label
    changes = []
    for name, (color, description) in LABELS.items():
        label = found.get(name)
        if label is None:
            run_gh(["api", "-X", "POST", f"repos/{repo}/labels", "-f", f"name={name}", "-f", f"color={color}",
                    "-f", f"description={description}"])
            changes.append(f"created the {name} label")
        elif (label.get("color") or "").lower() in FORMER_LABEL_COLORS.get(name, ()) \
                and label.get("description") == description:
            run_gh(["api", "-X", "PATCH", f"repos/{repo}/labels/{quote(label['name'])}", "-f", f"color={color}"])
            changes.append(f"recolored the {name} label from {label['color'].lower()} to {color}")
    return changes


def change_labels(repo: str, number: int, present: set[str], add: set[str], remove: set[str],
                  token: Optional[str]) -> dict:
    """Add `add` and remove `remove`, Projector's labels, in one `gh pr edit`, skipping what `present` already
    says. When the edit refuses a label to add, create the labels to add and edit once more; a label that
    already exists stays as it is. Gives the labels `added` and `removed`, or a `warning` when GitHub refused,
    because the labels are a view and their refusal never fails the command that changes them."""
    added, removed = sorted(add - present), sorted(remove & present)
    if not added and not removed:
        return {"added": [], "removed": [], "warning": None}
    args = ["pr", "edit", str(number), "--repo", repo, *[a for name in added for a in ("--add-label", name)],
            *[a for name in removed for a in ("--remove-label", name)]]
    try:
        try:
            run_gh(args, token)
        except ReviewError:
            if not added:
                raise
            for name in added:
                color, description = LABELS[name]
                with suppress(ReviewError):
                    run_gh(["api", "-X", "POST", f"repos/{repo}/labels", "-f", f"name={name}", "-f", f"color={color}",
                            "-f", f"description={description}"], token)
            run_gh(args, token)
    except ReviewError as exc:
        return {"added": [], "removed": [], "warning": f"left the labels on {repo}#{number} as they were: {exc}"}
    return {"added": added, "removed": removed, "warning": None}


def label_lines(labeled: Optional[dict]) -> list[str]:
    """What a review command did to the labels, and a warning when GitHub refused the change."""
    if not labeled:
        return []
    lines = [f"added the {name} label" for name in labeled["added"]]
    lines += [f"removed the {name} label" for name in labeled["removed"]]
    return lines + ([f"warning: {labeled['warning']}"] if labeled["warning"] else [])


def label_sign_off(repo: str, number: int, sha: str, current: dict, signed_off: bool, remove: set[str],
                   token: Optional[str]) -> dict:
    """Set `clean` when `sha` is signed off and is still the head of `current`, the pull request as just read,
    and take it off otherwise, removing `remove` in the same edit, as `change_labels` does."""
    # The labels describe the pull request's current head, so a push since the verdict takes `clean` off.
    clean = signed_off and (current.get("head") or {}).get("sha") == sha
    labeled = change_labels(repo, number, label_names(current), {CLEAN_LABEL} if clean else set(),
                            (set() if clean else {CLEAN_LABEL}) | remove, token)
    if CLEAN_LABEL in labeled["added"]:
        # A push between the read above and the edit queued its label workflow with an event that lists no
        # `clean`, so that job skips and leaves the label on a head no review has read. The head as it is
        # now decides; a push after this read lists `clean`, and its workflow takes the label off. The labels
        # never fail the command, so a read that fails leaves them as the edit made them.
        moved = {"head": {"sha": sha}}
        with suppress(ReviewError):
            moved = gh_json(["api", f"repos/{repo}/pulls/{number}"]) or moved
        if (moved.get("head") or {}).get("sha") != sha:
            taken = change_labels(repo, number, label_names(moved), set(), {CLEAN_LABEL}, token)
            labeled = {"added": [name for name in labeled["added"] if name not in taken["removed"]],
                       "removed": labeled["removed"], "warning": labeled["warning"] or taken["warning"]}
    return labeled


def relabel_head(repo: str, number: int, reviewer: str, pr: dict, also: tuple[str, ...] = ()) -> dict:
    """Bring `clean` in line with whether the head of `pr` is signed off, as `publish` does, for a head
    reviewed before, such as one a force-push returned to. It leaves `reviewing` and the commit status alone,
    and gives a `warning` rather than raising when the verdicts cannot be read."""
    sha = pr["head"]["sha"]
    try:
        verdict, _ = head_sign_off(repo, number, reviewer, sha, pr, also)
        token = reviewer_token(reviewer)
    except ReviewError as exc:
        return {"added": [], "removed": [], "warning": f"left the labels on {repo}#{number} as they were: {exc}"}
    return label_sign_off(repo, number, sha, pr, verdict["signed_off"], set(), token)


def reviews_in_progress(repo: str, number: int, reviewer: str, reviews: list[dict],
                        exclude: Optional[int] = None) -> bool:
    """Whether a start comment of the reviewer's on the pull request, other than `exclude`, still means a review
    in progress among `reviews`, as `is_live` decides."""
    at = now()
    return any(comment["id"] != exclude and is_live(comment, reviews, at)
               for comment in start_comments(repo, number, reviewer))


def clear_reviewing(repo: str, number: int, reviewer: str, token: Optional[str]) -> Optional[dict]:
    """Remove `reviewing` from the pull request once no start comment of the reviewer's means a review in
    progress, as `change_labels` does. Gives None when it changed nothing or the pull request cannot be read."""
    try:
        present = label_names(read_pull_request(repo, number))
        if REVIEWING_LABEL not in present or reviews_in_progress(repo, number, reviewer,
                                                                 reviewer_reviews(repo, number, reviewer)):
            return None
    except ReviewError:
        return None
    return change_labels(repo, number, present, set(), {REVIEWING_LABEL}, token)


def requires_check(repo: str, branch: str) -> bool:
    """Whether a ruleset on `branch`, the repository's default branch, requires the `projector/review` status."""
    contexts = run_gh(["api", "--paginate", f"repos/{repo}/rules/branches/{branch}",
                       "--jq", '.[] | select(.type == "required_status_checks") '
                               "| .parameters.required_status_checks[].context"]).split()
    return REVIEW_CONTEXT in contexts


def post_status(repo: str, sha: str, verdict: dict, token: Optional[str]) -> str:
    """Post the `projector/review` status that `verdict`, as `sign_off` gives it, sets on `sha`, the commit the
    verdict names, linking the review that decided it, and give the state it posted."""
    newest, count = verdict["newest"], verdict["open_threads"]
    if verdict["signed_off"]:
        state, description = "success", f"Clean: {newest['model']}"
    elif count:
        state, description = "failure", f"Changes requested: {count} open finding{'' if count == 1 else 's'}"
    else:
        state, description = "failure", f"Changes requested: {newest['model']}"
    link = ["-f", f"target_url={newest['url']}"] if newest.get("url") else []
    run_gh(["api", "-X", "POST", f"repos/{repo}/statuses/{sha}", "-f", f"state={state}",
            "-f", f"context={REVIEW_CONTEXT}", "-f", f"description={description[:140]}", *link], token)
    return state


def commit_status(repo: str, sha: str) -> Optional[str]:
    """The state of the `projector/review` status on `sha`, or None when no review posted one."""
    return run_gh(["api", f"repos/{repo}/commits/{sha}/status",
                   "--jq", f'.statuses[] | select(.context == "{REVIEW_CONTEXT}") | .state']).strip() or None


# The required check, which `project init` sets up for a repository that relies on Projector alone, as
# docs/projects/review-on-ready/readme.md § 2.5 describes

RULESET_NAME = "Projector review"
CLEAN_WORKFLOW_PATH = ".github/workflows/projector-clean.yml"


def ruleset() -> dict:
    """The ruleset that requires the `projector/review` status on the default branch, with no bypass."""
    return {"name": RULESET_NAME, "target": "branch", "enforcement": "active",
            "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}},
            "rules": [{"type": "required_status_checks",
                       "parameters": {"strict_required_status_checks_policy": False,
                                      "required_status_checks": [{"context": REVIEW_CONTEXT}]}}],
            "bypass_actors": []}


def default_branch(repo: str) -> str:
    return run_gh(["api", f"repos/{repo}", "--jq", ".default_branch"]).strip()


def create_ruleset(repo: str) -> None:
    """Create `ruleset` in the repository, which takes admin access, and a paid plan in a private repository."""
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "ruleset.json"
        path.write_text(json.dumps(ruleset()), encoding="utf-8")
        run_gh(["api", "-X", "POST", f"repos/{repo}/rulesets", "--input", str(path)])


# The SHA-256 digests of the clean workflows earlier releases wrote, which `init` replaces with the current one
# as its own rather than keeping them as a repository's edit. 0.8.14's removed the label without reading the pull
# request, so a queued or re-run job could take it off a head a review had signed off since the push. 0.8.15's to
# 0.10.20's took the label off again when a push moved the head while the step gave it back, even when a review
# had already signed the new head off.
EARLIER_CLEAN_WORKFLOWS = frozenset({"0da9345e4571de4cf28e74fe3de88c0b68866b94694b87404e186dfe2e92d113",
                                     "7d37c0568621f014e6cb6bfa18e6bb68ecff5bab3be1d11d8e703a18e091cd0b"})


def clean_workflow_text() -> str:
    """The workflow that takes `clean` off a pull request when a commit is pushed to it."""
    template = resources.files("projector").joinpath("templates/clean-workflow.yml").read_text(encoding="utf-8")
    return template.replace("{label}", CLEAN_LABEL).replace("{context}", REVIEW_CONTEXT)


def is_earlier_clean_workflow(text: str) -> bool:
    """Whether `text` is a clean workflow an earlier release of Projector wrote, unedited."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest() in EARLIER_CLEAN_WORKFLOWS


def backfill_statuses(repo: str, reviewer: str, also: tuple[str, ...] = ()) -> list[dict]:
    """Post the `success` status on the current head of each open pull request whose head is signed off, so a
    ruleset that starts requiring the check holds back none that a review has already signed off. Counts the
    verdicts as `status` does for `reviewer` and `also`. Gives each pull request's `number` and the `sha` it posted
    on."""
    rows = run_gh(["api", "--paginate", f"repos/{repo}/pulls?state=open&per_page=100",
                   "--jq", ".[] | {number, sha: .head.sha, visibility: .base.repo.visibility} | @json"]).splitlines()
    posted = []
    for pr in map(json.loads, filter(str.strip, rows)):
        verdict = sign_off(pr["sha"], verdicts(repo, pr["number"], reviewer, pr.get("visibility"), also),
                           census(repo, pr["number"])["open"])
        if verdict["signed_off"]:
            post_status(repo, pr["sha"], verdict, None)
            posted.append({"number": pr["number"], "sha": pr["sha"]})
    return posted


def named_repo(repo: Optional[str], cwd: Path, purpose: str) -> str:
    """The repository `review hold`, `review ready`, and `review finish` act on: `repo`, else the origin of the
    checkout `cwd` is in. Unlike the commands that follow a review, they never take one from review state: they
    move a pull request's draft state or delete comments, so they act only on a repository they were given or
    are run in. `purpose` completes the refusal outside a checkout, as "to hold a pull request in"."""
    if repo:
        return repo
    try:
        return origin_repo(checkout_root(cwd))
    except ReviewError as exc:
        raise ReviewError(f"{cwd} is not in a checkout whose origin is on GitHub, so there is no repository "
                          f"{purpose}; pass --repo owner/name") from exc


# Resolving which review a command means

def valid_loop(loop: Optional[str]) -> Optional[str]:
    """`loop`, refused unless it is a session id, since the watch daemon passes a session's id as the loop."""
    if loop is not None and not SESSION.match(loop):
        raise ReviewError(f"--loop {loop!r} is not a usable id; use up to 128 letters, digits, '.', '_' and '-', "
                          "starting with a letter or digit")
    return loop


def set_up_repos(root: Path, number: int) -> list[str]:
    """The repositories with a review of a pull request numbered `number` set up here."""
    states = (root / "prs").glob(f"*/*/{number}/*/state.json") if (root / "prs").is_dir() else []
    return sorted({f"{p.parents[3].name}/{p.parents[2].name}" for p in states})


def find_repo(root: Path, number: int, repo: Optional[str], cwd: Path) -> str:
    """The repository a command after setup means: --repo, else the one with a review of this pull
    request set up here, else the origin of the checkout the command runs in."""
    if repo:
        return repo
    found = set_up_repos(root, number)
    if len(found) == 1:
        return found[0]
    if len(found) > 1:
        raise ReviewError(f"reviews of #{number} are set up in {', '.join(found)}; pass --repo to pick one")
    try:
        return origin_repo(checkout_root(cwd))
    except ReviewError as exc:
        raise ReviewError(f"no review of #{number} is set up here; pass --repo owner/name") from exc


def find_model(root: Path, repo: str, number: int, model: Optional[str]) -> Optional[str]:
    """The model a command after setup means: --model, else the one model with a review of this pull
    request set up here, or None when none is."""
    if model is not None:
        model_key(model)
        return model
    folder = root / "prs" / repo / str(number)
    states = sorted(folder.glob("*/state.json")) if folder.is_dir() else []
    models = [json.loads(p.read_text(encoding="utf-8")).get("model") or p.parent.name for p in states]
    if len(models) > 1:
        raise ReviewError(f"reviews of {repo}#{number} by {', '.join(models)} are set up here; pass --model to "
                          "pick one")
    return models[0] if models else None


def review_paths(root: Path, repo: str, number: int, model: Optional[str]) -> Paths:
    """The paths of the review a command after setup means, refused when no review is set up here."""
    found = find_model(root, repo, number, model)
    if found is None:
        raise ReviewError(f"no review of {repo}#{number} is set up here; run "
                          f"`project review setup {number} --model <model-id>`")
    return Paths(root, repo, number, found)


# Commands

def setup(root: Path, number: int, checkout: Path, repo: Optional[str], reviewer: Optional[str],
          configured_reviewer: Optional[str], model: str, loop: Optional[str],
          rereview: bool, replace: Optional[int] = None, labels: bool = True,
          also: tuple[str, ...] = ()) -> dict:
    """`review setup`: lock the pull request's head for the model, check it out in a scratch worktree, post
    the start comment, and record the review. With `labels`, mark the pull request `reviewing`, and take off
    a `clean` that no clean verdict on this head supports, as a push leaves where no workflow removes it. A
    verdict by a login in `also`, which `review.reviewers` names, supports it as the reviewer's own does."""
    checkout = checkout_root(checkout)
    origin = origin_repo(checkout)
    if repo and repo.lower() != origin.lower():
        raise ReviewError(f"--repo {repo} is not this checkout's origin {origin}; run from a checkout of {repo}")
    repo = origin
    paths = Paths(root, repo, number, model)
    earlier = stored_state(paths) or {}
    recorded = (earlier.get("start_comment") or {}).get("id")
    pr = pull_request(repo, number)
    sha = pr["head"]["sha"]
    lock = take_lock(paths, sha, loop)
    try:
        operator = authenticated_login()
        reviewer = reviewer_login(reviewer, configured_reviewer, operator)
        starts = start_comments(repo, number, reviewer)
        if replace is not None:
            check_replaceable(starts, replace, model, reviewer, repo, number)
        check_duplicate([comment for comment in starts if comment["id"] != replace],
                        reviewer_reviews(repo, number, reviewer), model, recorded, number)
        merge_base = fetch_head(checkout, repo, pr)
        worktree = paths.worktree(sha)
        add_worktree(checkout, worktree, sha)
        trusted, why = trusted_head(repo, pr, operator)
        token = reviewer_token(reviewer)
        posted = gh_json(["api", f"repos/{repo}/issues/{number}/comments",
                          "-f", f"body={start_comment(model, sha)}"], token)
    except BaseException:
        lock.unlink(missing_ok=True)
        raise
    for comment in starts:
        # The review this machine set up before and never published, and the stopped session's that
        # --replace names, give way to this one.
        if comment["id"] in (recorded, replace):
            delete_comment(repo, comment["id"], token)
    labeled = None
    if labels:
        present = label_names(pr)
        stale, unread = set(), None
        if CLEAN_LABEL in present:
            # The start comment is posted and the lock held, so a failed read only keeps the label as it is.
            try:
                newest = newest_verdicts(sha, verdicts(repo, number, reviewer, repo_visibility(pr), also))
            except ReviewError as exc:
                unread = f"kept the clean label on {repo}#{number}, because its verdicts could not be read: {exc}"
            else:
                if not newest or newest[0]["verdict"] != "clean":
                    stale = {CLEAN_LABEL}
        labeled = change_labels(repo, number, present, {REVIEWING_LABEL}, stale, token)
        labeled["warning"] = labeled["warning"] or unread
    ensure_loop(root, loop)
    kept, removed = remove_superseded(paths, earlier.get("checkout"), earlier.get("worktrees", []), worktree)
    state = {
        "repo": repo,
        "number": number,
        "sha": sha,
        "base": merge_base,
        "base_ref": pr["base"]["ref"],
        "cross_repository": ((pr["head"].get("repo") or {}).get("full_name")) != repo,
        "trusted": trusted,
        "untrusted_because": why or None,
        "checkout": str(checkout),
        "worktree": str(worktree),
        # The worktrees `finish` removes: this head's, and an earlier head's that a held lock kept or that
        # would not come out.
        "worktrees": kept + [str(worktree)],
        "operator": operator,
        "reviewer": reviewer,
        "model": model,
        "identity": identity(model),
        "loop": loop,
        "rereview": rereview,
        "start_comment": {"id": posted["id"], "created_at": posted["created_at"]},
        "heads": 1,
    }
    write_state(paths, state)
    touch(lock)
    return dict(state, removed=removed, labels=labeled)


def check_replaceable(starts: list[dict], comment: int, model: str, reviewer: str, repo: str, number: int) -> None:
    """Refuse a --replace that names anything but one of this model's start comments on the pull request."""
    found = next((start for start in starts if start["id"] == comment), None)
    if found is None:
        raise ReviewError(f"comment {comment} is not a start comment {reviewer} posted on {repo}#{number}, so "
                          "--replace deletes nothing; pass the id that setup named when it refused")
    if identity(found["model"]) != identity(model):
        raise ReviewError(f"start comment {comment} is model {found['model']}'s, and --replace replaces only model "
                          f"{model}'s; another model's review is a second opinion that never stops this setup")


def check_duplicate(starts: list[dict], reviews: list[dict], model: str, recorded: Optional[int],
                    number: int) -> None:
    """Refuse a review while a live start comment shows the same model reviewing the pull request in
    another session: one this machine's state for the model does not record."""
    at = now()
    for comment in starts:
        if identity(comment["model"]) == identity(model) and comment["id"] != recorded \
                and is_live(comment, reviews, at):
            raise ReviewError(
                f"model {comment['model']} is already reviewing this pull request in another session: start comment "
                f"{comment['id']} ({comment.get('url') or 'no URL'}) names {comment['sha'][:7]}, posted "
                f"{comment['created_at']}; if that session has stopped, run `project review setup {number} "
                f"--model {model} --replace {comment['id']}` with the other flags you passed, which deletes that "
                "comment and sets this review up in its place")


def delete_comment(repo: str, comment: int, token: Optional[str] = None) -> None:
    try:
        run_gh(["api", "-X", "DELETE", f"repos/{repo}/issues/comments/{comment}"], token)
    except NotFound:
        pass


def move(paths: Paths, loop: Optional[str]) -> dict:
    number = paths.number
    state = read_state(paths)
    loop = loop if loop is not None else state.get("loop")
    fence(paths, state["sha"], loop)
    checkout = Path(state["checkout"])
    pr = pull_request(state["repo"], number)
    sha, old = pr["head"]["sha"], state["sha"]
    if sha == old:
        raise ReviewError(f"the head of {state['repo']}#{number} is still {old[:7]}; there is nothing to move")
    lock = take_lock(paths, sha, loop)
    try:
        merge_base = fetch_head(checkout, state["repo"], pr)
        worktree = paths.worktree(sha)
        add_worktree(checkout, worktree, sha)
        trusted, why = trusted_head(state["repo"], pr, state["operator"])
        token = reviewer_token(state["reviewer"])
        comment = state["start_comment"]["id"]
        body = start_comment(state["model"], sha, moved_from=old)
        run_gh(["api", "-X", "PATCH", f"repos/{state['repo']}/issues/comments/{comment}",
                "-f", f"body={body}"], token)
        reread = gh_json(["api", f"repos/{state['repo']}/issues/comments/{comment}"])
        if f"sha={sha}" not in (reread or {}).get("body", ""):
            raise ReviewError(f"the start comment {comment} still does not name {sha[:7]} after the edit; run "
                              f"`project review move {number}` again, which records the move only once the edit "
                              "reads back")
    except BaseException:
        lock.unlink(missing_ok=True)
        raise
    paths.lock(old).unlink(missing_ok=True)
    kept, removed = remove_superseded(paths, state["checkout"], state["worktrees"], worktree)
    moved_from = {"sha": old, "base": state["base"]}
    state.update(sha=sha, base=merge_base, moved_from=moved_from, base_ref=pr["base"]["ref"], worktree=str(worktree),
                 trusted=trusted, untrusted_because=why or None,
                 cross_repository=((pr["head"].get("repo") or {}).get("full_name")) != state["repo"],
                 heads=state["heads"] + 1, worktrees=kept + [str(worktree)])
    write_state(paths, state)
    touch(lock)
    return dict(state, removed=removed)


def held_heads(paths: Paths) -> set[str]:
    """The short SHAs of the heads whose lock this model holds and is not yet stale: a review that may still
    be reading its worktree."""
    return {lock.stem[:SHORT] for lock in paths.locks() if lock_age(lock) <= STALE_AFTER}


def remove_superseded(paths: Paths, checkout: Optional[str], listed: list[str],
                      current: Path) -> tuple[list[str], list[str]]:
    """Remove the worktrees of the model's earlier heads of the pull request that `listed` names, once
    `current` exists for the head under review, and return the worktrees kept and those removed.

    A worktree whose head's lock is held stays, since a review may still be reading it, and so does one
    that will not come out; `finish` removes both. A failure here never fails the setup or move that
    called it, which has already posted or edited its start comment."""
    held = held_heads(paths)
    kept, removed = [], []
    for path in map(Path, dict.fromkeys(listed)):
        if path == current or not path.exists():
            continue
        if path.name in held:
            kept.append(str(path))
            continue
        try:
            remove_worktree(checkout, path, paths.worktrees)
        except (ReviewError, OSError):
            kept.append(str(path))
            continue
        removed.append(str(path))
    if removed and checkout:
        with suppress(ReviewError):
            git("-C", checkout, "worktree", "prune")
    return kept, removed


def remove_worktree(checkout: Optional[str], path: Path, folder: Path) -> None:
    """Remove one scratch worktree with `git worktree remove` in the checkout that made it. When that
    checkout is gone or no longer lists it, a worktree inside `folder` is deleted outright; Git refuses to
    remove any other path."""
    try:
        if checkout is None:
            raise ReviewError(f"no checkout is recorded for {path}")
        git("-C", checkout, "worktree", "remove", "--force", str(path))
    except ReviewError:
        if not path.is_relative_to(folder):
            raise
        shutil.rmtree(path)


def finish(root: Path, number: int, repo: Optional[str], model: Optional[str], force: bool, cwd: Path,
           labels: bool = True, holder: Optional[str] = None) -> dict:
    """`review finish`: end one model's review of the pull request on this machine. As the reviewer, delete
    the review's start comment and every other start comment of the model's that `is_live` no longer
    counts; with `labels`, remove `reviewing` once no start comment means a review in progress; remove every
    scratch worktree the state lists; clear the locks; and delete the state, keeping the loop's record.
    Refuses while the review is unpublished unless `force`, and succeeds when there is nothing to clean, so
    a second run changes nothing.

    With `holder`, finish ends the review only while the lock on its head names that loop. Under the
    `review_mutex` the watch daemon clears a lock under, it checks the lock, removes the worktrees while the
    lock still keeps every setup off the head, and only then takes that loop's locks and the state off disk,
    all before it changes anything on GitHub. A worktree whose head another loop's lock holds stays. A review
    handed over to another loop keeps its state, lock, worktrees, and start comment, and finish refuses.

    The repository is `repo`, else the origin of the checkout `cwd` is in, never one taken from review state,
    so a run in one repository cannot end another's review of a pull request with the same number. Every
    refusal comes before anything is deleted."""
    named = repo
    repo = named_repo(repo, cwd, "to finish a review in")
    model = find_model(root, repo, number, model)
    result: dict = {"repo": repo, "number": number, "model": model, "comments": [], "worktrees": [],
                    "released": [], "state": False, "labels": None}
    paths = Paths(root, repo, number, model) if model else None
    state = stored_state(paths) if paths else None
    elsewhere = [found for found in set_up_repos(root, number) if found.lower() != repo.lower()]
    if state is None and named is None and elsewhere:
        raise ReviewError(f"no review of {repo}#{number}, this checkout's origin, is set up here, and a review of "
                          f"#{number} in {listed(elsewhere)} is; pass --repo to name the review to finish")
    if paths is None:
        return result
    if state is not None:
        if (state.get("repo") or "").lower() != repo.lower():
            raise ReviewError(f"the review state in {paths.folder} names {state.get('repo')}, not {repo}, so "
                              "finish leaves it alone")
        recorded = (state.get("start_comment") or {}).get("id")
        if recorded and not force:
            raise ReviewError(unfinished(state, recorded))
        if holder is not None:
            with review_mutex(paths.folder):
                if stored_state(paths) != state:
                    raise ReviewError(f"the review state of {repo}#{number} by model {model} changed while finish "
                                      "read it, so finish leaves it to the review that wrote it")
                check_lock(paths, state["sha"], holder)
                # The worktrees go while the lock still holds the head, so no setup can take it and add a
                # worktree at a path this removes. One whose head another loop's lock holds is that loop's.
                held, others = [], set()
                for lock in paths.locks():
                    found = read_lock(lock)
                    if found is not None and found.loop == holder:
                        held.append(lock)
                    else:
                        others.add(lock.stem[:SHORT])
                result["worktrees"] = remove_worktrees(paths, state, frozenset(others))
                for lock in held:
                    lock.unlink(missing_ok=True)
                result["released"] = [str(lock) for lock in held]
                paths.request.unlink(missing_ok=True)
                paths.state.unlink(missing_ok=True)
                result["state"] = True
        result["comments"] = finished_starts(state, recorded)
        if result["comments"] or labels:
            token = reviewer_token(state["reviewer"])
            for comment in result["comments"]:
                delete_comment(repo, comment, token)
            if labels:
                result["labels"] = clear_reviewing(repo, number, state["reviewer"], token)
        if holder is None:
            result["worktrees"] = remove_worktrees(paths, state)
    if holder is None:
        result["released"] = [str(lock) for lock in release(paths)]
        paths.request.unlink(missing_ok=True)
        if state is not None:
            paths.state.unlink(missing_ok=True)
            result["state"] = True
    with suppress(OSError):
        paths.folder.rmdir()
    return result


def unfinished(state: dict, recorded: int) -> str:
    """Why `finish` refuses a review whose state still records its start comment: a review set up and not
    published, or a publish that posted the review and stopped before it deleted the comment."""
    repo, number, model, sha = state["repo"], state["number"], state["model"], state["sha"][:7]
    discard = f"`project review finish {number} --repo {repo} --force`"
    published = state.get("published") or {}
    if published.get("sha") == state["sha"]:
        return (f"model {model}'s publish of its review of {repo}#{number} at {sha} did not finish: review "
                f"{published['id']} is posted, and start comment {recorded} still stands; run the same "
                f"`project review publish {number}` command again to finish it, or skip the rest with {discard}")
    return (f"model {model}'s review of {repo}#{number} at {sha} is unpublished, and its start comment "
            f"{recorded} still says it is in progress; publish it first, or discard it with {discard}, as when "
            "the pull request closed")


def finished_starts(state: dict, recorded: Optional[int]) -> list[int]:
    """The start comments `finish` deletes: the review's own, and every other of its model's that no longer
    means a review in progress. A pull request GitHub no longer shows has none."""
    repo, number, reviewer = state["repo"], state["number"], state["reviewer"]
    try:
        starts = [comment for comment in start_comments(repo, number, reviewer)
                  if identity(comment["model"]) == identity(state["model"])]
        reviews = reviewer_reviews(repo, number, reviewer) if starts else []
    except NotFound:
        return []
    at = now()
    return [comment["id"] for comment in starts if comment["id"] == recorded or not is_live(comment, reviews, at)]


def remove_worktrees(paths: Paths, state: dict, kept: frozenset[str] = frozenset()) -> list[str]:
    """Remove every scratch worktree the state lists, except one named by a short SHA in `kept`, then prune
    the checkout's record of them, and return those removed. When the checkout that made one is gone or no
    longer lists it, a worktree in the review's own worktree folder is deleted outright; Git refuses to remove
    any other path."""
    checkout = state["checkout"]
    removed = []
    for path in map(Path, dict.fromkeys(state["worktrees"])):
        if not path.exists() or path.name in kept:
            continue
        remove_worktree(checkout, path, paths.worktrees)
        removed.append(str(path))
    with suppress(ReviewError):
        git("-C", checkout, "worktree", "prune")
    with suppress(OSError):
        paths.worktrees.rmdir()
    return removed


def finish_lines(result: dict) -> list[str]:
    """`review finish` without --json: what it deleted, removed, and released."""
    where = f"{result['repo'] or ''}#{result['number']}" + (f" by model {result['model']}" if result["model"] else "")
    if not (result["state"] or result["comments"] or result["worktrees"] or result["released"]):
        return [f"no review of {where} is set up here; there is nothing to finish"]
    count = len(result["released"])
    labeled = result.get("labels") or {}
    return ([f"finished the review of {where}"]
            + [f"deleted start comment {comment}" for comment in result["comments"]]
            + [f"removed the {name} label" for name in labeled.get("removed") or []]
            + ([f"warning: {labeled['warning']}"] if labeled.get("warning") else [])
            + [f"removed worktree {path}" for path in result["worktrees"]]
            + ([f"released {count} lock{'' if count == 1 else 's'}"] if count else [])
            + (["deleted its state; the loop's record of published reviews stays"] if result["state"] else []))


def prune(root: Path, repo: Optional[str], apply: bool) -> dict:
    """`review prune`: find every scratch worktree under the state directory that no review needs, and with
    `apply` remove it. A review needs the worktree of its current head while its pull request is open, and
    the worktree of any head whose lock is held and not yet stale. Everything else goes: an earlier head's
    worktree, one made before each model kept its own folder, one no review set up here names, and a closed
    pull request's. Asks GitHub only whether each pull request with a review set up here is still open, and
    keeps that review's worktree when it cannot tell. Reads the locks and states once before those requests,
    and again for each worktree just before removing it, so a review set up meanwhile keeps its own. `repo`
    limits the sweep to one repository."""
    base = root / "worktrees"
    wanted = (lambda slug: slug.lower() == repo.lower()) if repo else (lambda slug: True)
    keep: dict[Path, str] = {}
    current: dict[Path, tuple[str, int]] = {}
    reviewed: set[tuple[str, ...]] = set()
    if (root / "prs").is_dir():
        for lock in (root / "prs").glob("*/*/*/*/*.lock"):
            owner, name, number, key = lock.parts[-5:-1]
            if wanted(f"{owner}/{name}") and lock_age(lock) <= STALE_AFTER:
                keep[(base / owner / name / number / key / lock.stem[:SHORT]).resolve()] = "its head's lock is held"
        for found in (root / "prs").glob("*/*/*/*/state.json"):
            owner, name, number, key = found.parts[-5:-1]
            if not wanted(f"{owner}/{name}"):
                continue
            reviewed.add((owner, name, number, key))
            try:
                worktree = json.loads(found.read_text(encoding="utf-8")).get("worktree")
            except (OSError, ValueError):
                worktree = None
            if worktree and number.isdigit():
                current[Path(worktree).resolve()] = (f"{owner}/{name}", int(number))
    open_states: dict[tuple[str, int], str] = {}
    for path, (slug, number) in sorted(current.items()):
        if path in keep or not path.exists():
            continue
        if (slug, number) not in open_states:
            try:
                open_states[(slug, number)] = read_pull_request(slug, number).get("state") or "unknown"
            except ReviewError as exc:
                open_states[(slug, number)] = f"unreadable: {exc}"
        state = open_states[(slug, number)]
        if state == "open":
            keep[path] = "the current head of an open pull request's review"
        elif state.startswith("unreadable"):
            keep[path] = f"GitHub could not say whether {slug}#{number} is open ({state.split(': ', 1)[1]})"
    result: dict = {"repo": repo, "apply": apply, "removed": [], "kept": [], "failed": []}
    candidates: list[tuple[Path, str]] = []
    for folder in sorted(base.glob("*/*/*")) if base.is_dir() else []:
        owner, name, number = folder.parts[-3:]
        if not wanted(f"{owner}/{name}") or not is_folder(folder):
            continue
        for child in sorted(folder.iterdir()):
            if not is_folder(child):
                result["kept"].append(not_a_worktree(child))
                continue
            reviewed_model = (owner, name, number, child.name) in reviewed
            if (child / ".git").exists() or (SHORT_SHA.match(child.name) and not reviewed_model):
                candidates.append((child, "made before each model kept its own worktree folder"))
                continue
            for path in sorted(child.iterdir()):
                if not is_folder(path):
                    result["kept"].append(not_a_worktree(path))
                    continue
                if not reviewed_model:
                    why = "no review of the pull request by this model is set up here"
                elif path.resolve() in current:
                    why = (f"{owner}/{name}#{number} is closed; `project review finish {number} --repo "
                           f"{owner}/{name} --force` ends its review")
                else:
                    why = "the worktree of an earlier head"
                candidates.append((path, why))
    repositories: set[Path] = set()
    for path, why in candidates:
        reason = keep.get(path.resolve()) or needed_now(root, base, path, current)
        if reason:
            result["kept"].append({"path": str(path), "reason": reason})
            continue
        entry = {"path": str(path), "reason": why}
        if apply:
            try:
                repositories.update(remove_scratch(path, base))
            except (ReviewError, OSError) as exc:
                result["failed"].append(dict(entry, error=str(exc)))
                continue
            for parent in path.parents:
                if parent == base or not parent.is_relative_to(base):
                    break
                with suppress(OSError):
                    parent.rmdir()
        result["removed"].append(entry)
    for repository in sorted(repositories):
        with suppress(ReviewError):
            git("--git-dir", str(repository), "worktree", "prune")
    return result


def is_folder(path: Path) -> bool:
    """Whether `path` is a directory itself, not a link to one: the only entry `prune` removes."""
    return path.is_dir() and not path.is_symlink()


def not_a_worktree(path: Path) -> dict:
    """The kept entry for a file or link that sits where `prune` looks for worktrees, such as a summary a
    reviewer saved there; it is no scratch worktree, so `prune` leaves it."""
    kind = "a link" if path.is_symlink() else "a file"
    return {"path": str(path), "reason": f"{kind}, not a worktree; prune removes only worktree folders"}


def needed_now(root: Path, base: Path, path: Path, current: dict[Path, tuple[str, int]]) -> Optional[str]:
    """Why a review set up since `prune` read the locks and states needs the worktree at `path` after all,
    checked again just before `prune` removes it: its head's lock is held and not yet stale, or the review's
    state now names it as the current head's when it named another before. None when nothing needs it."""
    parts = path.relative_to(base).parts
    if len(parts) != 5:
        return None
    folder = root / "prs" / Path(*parts[:4])
    for lock in folder.glob("*.lock"):
        try:
            if lock.stem[:SHORT] == parts[4] and lock_age(lock) <= STALE_AFTER:
                return "its head's lock is held"
        except OSError:
            continue
    try:
        named = json.loads((folder / "state.json").read_text(encoding="utf-8")).get("worktree")
    except (OSError, ValueError):
        return None
    if named and Path(named).resolve() == path.resolve() and path.resolve() not in current:
        return "the current head of a review set up while prune ran"
    return None


def scratch_repository(path: Path) -> Optional[Path]:
    """The Git directory of the checkout that made the worktree at `path`, read from the worktree's `.git`
    file, or None when it names none that still exists."""
    try:
        pointer = (path / ".git").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not pointer.startswith("gitdir:"):
        return None
    admin = Path(pointer.removeprefix("gitdir:").strip())
    try:
        common = (admin / (admin / "commondir").read_text(encoding="utf-8").strip()).resolve()
    except OSError:
        return None
    return common if common.is_dir() else None


def remove_scratch(path: Path, base: Path) -> list[Path]:
    """Remove one worktree folder with `git worktree remove` in the checkout that made it, or outright when
    that fails. Returns the Git directories to prune."""
    if not is_folder(path) or not path.resolve().is_relative_to(base.resolve()):
        raise ReviewError(f"{path} is no folder inside {base}, so prune leaves it alone")
    repository = scratch_repository(path)
    if repository is not None:
        with suppress(ReviewError):
            git("--git-dir", str(repository), "worktree", "remove", "--force", str(path))
    if path.exists():
        shutil.rmtree(path)
    return [repository] if repository is not None else []


def prune_lines(result: dict) -> list[str]:
    """`review prune` without --json: what it removed or would remove, what it kept and why, and how to
    remove the rest."""
    verb = "removed" if result["apply"] else "would remove"
    lines = ([f"{verb} {entry['path']}: {entry['reason']}" for entry in result["removed"]]
             + [f"kept {entry['path']}: {entry['reason']}" for entry in result["kept"]]
             + [f"could not remove {entry['path']}: {entry['error']}" for entry in result["failed"]])
    count = len(result["removed"])
    noun = f"{count} scratch worktree{'' if count == 1 else 's'}"
    if not count and not result["failed"]:
        lines.append("no scratch worktree is left over; there is nothing to prune")
    elif result["apply"]:
        lines.append(f"removed {noun}")
    else:
        named = f" --repo {result['repo']}" if result["repo"] else ""
        lines.append(f"{noun} can go; run `project review prune --apply{named}` to remove them")
    return lines


THREADS_QUERY = """query($o:String!,$r:String!,$n:Int!,$after:String){ repository(owner:$o,name:$r){
  pullRequest(number:$n){ author{ login } reviewThreads(first:100, after:$after){
    pageInfo{ hasNextPage endCursor }
    nodes{ id isResolved resolvedBy{ login } isOutdated path line originalLine
      comments(first:50){ nodes{ databaseId body } } } } } } }"""


def touch_review(root: Path, repo: str, number: int, model: Optional[str], loop: Optional[str]) -> None:
    """`touch_head` for this machine's review of the pull request by `model`, or by the one model with a review set
    up here when `model` is None. Several models set up and no `model`, or no review at all, touch nothing, since
    census needs none."""
    try:
        found = find_model(root, repo, number, model)
        paths = Paths(root, repo, number, found) if found else None
        state = stored_state(paths) if paths else None
    except (ReviewError, ValueError):
        return
    if paths is not None and state is not None:
        touch_head(paths, state, loop)


def census(repo: str, number: int, root: Optional[Path] = None, model: Optional[str] = None,
           loop: Optional[str] = None) -> dict:
    """Every Projector finding thread on the pull request, read to the last page, with its
    replies, so the review can verify and settle each one from this one list. Given the review
    state directory `root`, it first touches the lock of `model`'s review, as `touch_review` says."""
    if root is not None:
        touch_review(root, repo, number, model, loop)
    owner, name = repo.split("/", 1)
    threads, after, author = [], None, None
    while True:
        args = ["api", "graphql", "-f", f"query={THREADS_QUERY}", "-f", f"o={owner}", "-f", f"r={name}",
                "-F", f"n={number}"]
        if after:
            args += ["-f", f"after={after}"]
        page = gh_json(args)
        pr = ((page or {}).get("data") or {}).get("repository", {}).get("pullRequest")
        if pr is None:
            raise ReviewError(f"{repo}#{number} does not exist or is not visible to this account")
        author = (pr.get("author") or {}).get("login")
        connection = pr["reviewThreads"]
        for node in connection["nodes"]:
            comments = (node.get("comments") or {}).get("nodes") or []
            if comments and FINDING_MARKER in (comments[0].get("body") or ""):
                threads.append({
                    "id": node["id"],
                    "path": node.get("path"),
                    "line": node.get("line") if node.get("line") is not None else node.get("originalLine"),
                    "outdated": bool(node.get("isOutdated")),
                    "resolved": bool(node.get("isResolved")),
                    "resolved_by": (node.get("resolvedBy") or {}).get("login"),
                    "comments": [{"id": c.get("databaseId"), "body": c.get("body") or ""} for c in comments],
                })
        if not connection["pageInfo"]["hasNextPage"]:
            break
        after = connection["pageInfo"]["endCursor"]
    resolved = sum(1 for t in threads if t["resolved"])
    return {"author": author, "total": len(threads), "resolved": resolved, "open": len(threads) - resolved,
            "threads": threads}


def census_lines(result: dict) -> list[str]:
    noun = "thread" if result["total"] == 1 else "threads"
    lines = [f"{result['total']} finding {noun}: {result['resolved']} resolved, {result['open']} open"]
    for t in result["threads"]:
        if not t["resolved"]:
            lines.append(f"{t['path']}:{t['line']}{' outdated' if t['outdated'] else ''}")
    return lines


# Settling a finding thread

# What each result does to the thread, as review-pr/SKILL.md § Verify earlier findings describes: resolve it,
# unresolve it, or leave it as it is.
SETTLED = {"fixed": True, "accepted": True, "withdrawn": True, "kept": None, "reopened": False}
# A Projector marker at the start of a line, which a reply's body leaves to `settle`.
ANY_MARKER = re.compile(r"^\s*<!--\s*projector-", re.M)
THREAD_QUERY = """query($t:ID!){ node(id:$t){ ... on PullRequestReviewThread { isResolved resolvedBy{ login }
  pullRequest{ number author{ login } repository{ nameWithOwner } }
  first: comments(first:1){ nodes{ body } }
  last: comments(last:1){ nodes{ databaseId body } } } } }"""
REPLY_MUTATION = """mutation($t:ID!,$b:String!){
  addPullRequestReviewThreadReply(input:{pullRequestReviewThreadId:$t, body:$b}){ comment{ databaseId } } }"""
RESOLVE_MUTATION = """mutation($t:ID!){ resolveReviewThread(input:{threadId:$t}){ thread{ isResolved } } }"""
UNRESOLVE_MUTATION = """mutation($t:ID!){ unresolveReviewThread(input:{threadId:$t}){ thread{ isResolved } } }"""


def verify_marker(result: str, sha: str, model: str) -> str:
    """The line that opens a reviewer's reply on a finding thread, so neither loop reads the reply as a new
    finding or as the author answering."""
    return f"<!-- projector-verify v=1 result={result} sha={sha} model={model} -->"


def finding_thread(repo: str, number: int, thread: str) -> dict:
    """The Projector finding thread `thread` on the pull request as GitHub has it now: whether it is
    `resolved` and by whom, the pull request's `author`, and its `last` comment. Refuses any other thread,
    comment, or id."""
    wrong = (f"{thread} is not a review thread on {repo}#{number}; pass a thread's id from "
             f"`project review census {number} --json`")
    try:
        found = gh_json(["api", "graphql", "-f", f"query={THREAD_QUERY}", "-f", f"t={thread}"])
    except NotFound as exc:
        raise ReviewError(wrong) from exc
    node = ((found or {}).get("data") or {}).get("node") or {}
    pr = node.get("pullRequest") or {}
    if pr.get("number") != number or ((pr.get("repository") or {}).get("nameWithOwner") or "").lower() != repo.lower():
        raise ReviewError(wrong)
    first = (node["first"]["nodes"] or [{}])[0]
    if FINDING_MARKER not in (first.get("body") or ""):
        raise ReviewError(f"thread {thread} on {repo}#{number} carries no Projector finding; another reviewer's "
                          "thread is theirs to settle")
    return {"resolved": bool(node.get("isResolved")), "resolved_by": (node.get("resolvedBy") or {}).get("login"),
            "author": (pr.get("author") or {}).get("login"), "last": (node["last"]["nodes"] or [{}])[-1]}


def overruled(found: dict, reviewer: str) -> bool:
    """Whether the pull request's author resolved the finding thread on a pull request the reviewer did not
    write. That resolution is the owner's decision, and the reviewer does not reverse it."""
    author, by = (found.get("author") or "").lower(), (found.get("resolved_by") or "").lower()
    return found["resolved"] and bool(author) and by == author and author != reviewer.lower()


def reply_text(body_path: Path) -> str:
    if not body_path.is_file():
        raise ReviewError(f"the body file {body_path} does not exist; write the reply there first")
    text = body_path.read_text(encoding="utf-8").strip()
    if not text:
        raise ReviewError("the body is empty; say what at this head settles the finding, or what still fails")
    if ANY_MARKER.search(text):
        raise ReviewError("leave the marker out of the body; settle writes it from the review's state")
    return text


def settle(paths: Paths, thread: str, result: str, body_path: Path, loop: Optional[str] = None) -> dict:
    """`review settle`: as the reviewer, reply on a finding thread with the verify marker filled from the
    review's state, resolve or unresolve the thread as `result` asks, and read both back. A reply already
    carrying the same marker as the thread's last comment is not posted again, so a run that stopped after
    replying finishes when it runs again. `loop`, or else the review's own, must be the one its lock names.
    It refuses to reopen a thread that the pull request's author resolved, unless that author is the reviewer."""
    if result not in SETTLED:
        raise ReviewError(f"--result must be one of {', '.join(SETTLED)}, not {result}")
    state = read_state(paths)
    fence(paths, state["sha"], loop if loop is not None else state.get("loop"))
    repo, number = state["repo"], state["number"]
    text = reply_text(body_path)
    marker = verify_marker(result, state["sha"], state["model"])
    found = finding_thread(repo, number, thread)
    if result == "reopened" and overruled(found, state["reviewer"]):
        raise ReviewError(f"{found['resolved_by']} wrote {repo}#{number} and resolved thread {thread}, so it is the "
                          "owner's decision and stays resolved; if the owner declined the finding, name it in the "
                          "review body as declined, and if the owner resolved it as fixed and it still fails, post "
                          "a new finding on the code at this head")
    token = reviewer_token(state["reviewer"])
    if (found["last"].get("body") or "").startswith(marker):
        comment = found["last"]["databaseId"]
    else:
        posted = gh_json(["api", "graphql", "-f", f"query={REPLY_MUTATION}", "-f", f"t={thread}",
                          "-f", f"b={marker}\n{text}\n"], token)
        comment = posted["data"]["addPullRequestReviewThreadReply"]["comment"]["databaseId"]
    wanted = SETTLED[result]
    if wanted is not None:
        run_gh(["api", "graphql", "-f", f"query={RESOLVE_MUTATION if wanted else UNRESOLVE_MUTATION}",
                "-f", f"t={thread}"], token)
    reply = gh_json(["api", f"repos/{repo}/pulls/comments/{comment}"]) or {}
    if not (reply.get("body") or "").startswith(marker):
        raise ReviewError(f"reply {comment} on thread {thread} does not open with {marker} when read back; check it "
                          f"at {reply.get('html_url') or 'the pull request'} and run settle again")
    resolved = finding_thread(repo, number, thread)["resolved"]
    if wanted is not None and resolved != wanted:
        raise ReviewError(f"thread {thread} is {'resolved' if resolved else 'open'} after {result}; run settle "
                          "again")
    return {"repo": repo, "number": number, "thread": thread, "result": result, "sha": state["sha"],
            "model": state["model"], "comment": comment, "url": reply.get("html_url"), "resolved": resolved}


def settle_lines(result: dict) -> list[str]:
    """`review settle` without --json: the reply it posted and where the thread stands."""
    stands = "resolved" if result["resolved"] else "open"
    return [f"replied {result['result']} on thread {result['thread']} of {result['repo']}#{result['number']} at "
            f"{result['sha'][:7]}: {result['url'] or 'comment ' + str(result['comment'])}",
            f"the thread is {stands}"]


# Incremental reviews

class Unmeasurable(ReviewError):
    pass


def git_run(checkout: Path, *args: str, stdin: bytes = b"", ok: tuple[int, ...] = (0,)) -> subprocess.CompletedProcess:
    """Run git in the checkout for its bytes and exit status; a status outside `ok` cannot be measured."""
    result = subprocess.run(["git", "-C", str(checkout), *args], input=stdin, capture_output=True)
    if result.returncode not in ok:
        raise Unmeasurable(f"git {' '.join(args[:3])} exited {result.returncode}: "
                           f"{result.stderr.decode('utf-8', 'replace').strip()}")
    return result


def decoded(output: bytes) -> str:
    return output.decode("utf-8", "replace")


def is_ancestor(checkout: Path, ancestor: str, descendant: str) -> bool:
    return git_run(checkout, "merge-base", "--is-ancestor", ancestor, descendant, ok=(0, 1)).returncode == 0


def merges_base(checkout: Path, old: str, new: str, new_base: str) -> bool:
    """Whether `new` brought in the base it now forks from through a merge commit since `old`."""
    if is_ancestor(checkout, new_base, old):
        return False
    merges = decoded(git_run(checkout, "rev-list", "--merges", f"{old}..{new}").stdout).split()
    return any(is_ancestor(checkout, new_base, merge) for merge in merges)


def patch_ids(checkout: Path, base: str, head: str) -> set[str]:
    """The stable patch id of each commit in base..head other than merges, as range-diff matches them."""
    commits = git_run(checkout, "rev-list", "--no-merges", f"{base}..{head}").stdout
    if not commits.strip():
        return set()
    patches = git_run(checkout, "diff-tree", "--stdin", "--root", "-r", "-p", "--no-renames", stdin=commits).stdout
    ids = git_run(checkout, "patch-id", "--stable", stdin=patches).stdout
    return {line.split()[0] for line in decoded(ids).splitlines() if line.strip()}


@dataclass
class Measurement:
    kind: str
    unchanged_commits: Optional[bool]
    conflicts: list[str]
    insertions: int
    deletions: int
    files: list[str]
    unreadable: list[str]
    patch: str


def measure(checkout: Path, old: str, old_base: str, new: str, new_base: str) -> Measurement:
    """What the pull request's diff against its base gained or lost from head `old` to head `new`.

    A diff of the two heads would also count what a merge or a rebase brought
    in from the base. So when the merge base moved, `old`'s change is replayed
    onto the new one with `merge-tree`, which needs no ancestry between the
    heads, and the result is diffed against `new`. A conflicting replay keeps
    diff3 markers in the file, so the diff shows how the author resolved it.
    `old_base` is the merge base recorded when `old` was reviewed, because
    after a stack's parent is rewritten, the merge base Git would compute
    brings the parent's old commits into the replay. `merge-tree` writes
    objects and touches neither the working tree nor the index.

    Raises Unmeasurable when the checkout lacks a commit or the replay cannot
    run, as on a Git older than 2.40, which has no `--merge-base`."""
    for sha, what in ((old, "the earlier head"), (old_base, "its recorded merge base"),
                      (new, "the head"), (new_base, "the head's merge base")):
        if git_run(checkout, "cat-file", "-e", f"{sha}^{{commit}}", ok=(0, 1, 128)).returncode:
            raise Unmeasurable(f"the checkout lacks {what} {sha[:7]}")
    moved = old_base != new_base
    conflicts: list[str] = []
    tree = old
    if moved:
        # With -z the output is the tree, each conflicted path, an empty field, and then messages.
        replay = git_run(checkout, "-c", "merge.conflictStyle=diff3", "merge-tree", "--write-tree", "--name-only",
                         "-z", f"--merge-base={old_base}", new_base, old, ok=(0, 1))
        fields = decoded(replay.stdout).split("\0")
        tree = fields[0].strip()
        if replay.returncode == 1:
            end = fields.index("", 1) if "" in fields[1:] else len(fields)
            conflicts = list(dict.fromkeys(fields[1:end]))

    def diff(*options: str) -> str:
        return decoded(git_run(checkout, "diff-tree", "-r", "--no-renames", *options, tree, new).stdout)

    numstat, raw = diff("--numstat", "-z").split("\0"), diff("--raw", "-z").split("\0")
    insertions = deletions = 0
    files, unreadable = [], []
    for row in numstat:
        if not row:
            continue
        added, removed, path = row.split("\t", 2)
        files.append(path)
        if added == "-":
            unreadable.append(path)
        else:
            insertions, deletions = insertions + int(added), deletions + int(removed)
    # --raw -z gives each file's ":<old mode> <new mode> <old id> <new id> <status>" and then its path.
    for status, path in zip(raw[0::2], raw[1::2]):
        modes = status.lstrip(":").split()[:2]
        if any(mode in ("120000", "160000") for mode in modes) and path not in unreadable:
            unreadable.append(path)
    patch = diff("-p")
    ancestor = is_ancestor(checkout, old, new)
    if ancestor:
        kind = "push" if not moved else "merge" if merges_base(checkout, old, new, new_base) else "retarget"
        unchanged = None
    else:
        kind = "rebase" if moved else "rewrite"
        unchanged = patch_ids(checkout, old_base, old) <= patch_ids(checkout, new_base, new)
    return Measurement(kind, unchanged, conflicts, insertions, deletions, files, unreadable, patch)


class Refused(Exception):
    pass


def gate_passed(state: dict) -> bool:
    record = state.get("gate") or {}
    return record.get("sha") == state["sha"] and record.get("exit_code") == 0


def producer(version: Optional[str], model: str, effort: Optional[str]) -> str:
    """What produced a review, for a refusal to name: a marker that names no version reads as `unknown`."""
    return f"Projector {version or 'unknown'}, model {model}, " + (f"effort {effort}" if effort else "no effort")


def incremental_rules(root: Path, state: dict, loop: Optional[str], enabled: bool,
                      reviews: Optional[list[dict]] = None) -> dict:
    """Whether the head may have an incremental review, with the change measured since this loop's
    last full review of the pull request.

    These are the facts a read of the change cannot see, and `review interdiff`
    and `publish --incremental` both apply them. They are checked in order, and
    the first that fails is the `reason`. The gate rule is last, so a refusal
    that names it means every other rule passed, and `needs_gate` says so: a
    moved merge base brings in code no review ran beside the pull request's own,
    so the head needs a passing `project review gate` of its own. `reviews` is
    the reviewer's listing from `reviewer_reviews`, read here when not given."""
    result: dict = {"incremental": False, "reason": None, "needs_gate": False, "from": None, "review": None,
                    "kind": None, "unchanged_commits": None, "conflicts": None, "insertions": None,
                    "deletions": None, "files": [], "patch": ""}
    repo, number, sha = state["repo"], state["number"], state["sha"]
    try:
        if not enabled:
            raise Refused("review.incremental is false")
        if loop is None:
            raise Refused("this review runs in no loop, so it has no full review of its own to build on")
        if not state.get("trusted"):
            raise Refused(f"the head {sha[:7]} is untrusted ({state.get('untrusted_because') or 'no reason recorded'})")
        entries = [r for r in read_record(root, loop) if r.get("repo") == repo and r.get("number") == number]
        if entries and entries[-1].get("verdict") != "clean":
            raise Refused(f"the newest verdict in loop {loop}'s record requests changes")
        if entries and entries[-1].get("sha") == sha:
            raise Refused(f"loop {loop} already published a verdict on {sha[:7]}")
        full = next((r for r in reversed(entries) if not r.get("from")), None)
        if full is None or full.get("verdict") != "clean":
            raise Refused(f"loop {loop}'s record holds no clean full review of {repo}#{number}")
        result["from"] = full["sha"]
        if reviews is None:
            reviews = reviewer_reviews(repo, number, state["reviewer"])
        earlier = next((r for r in reviews if r.get("id") == full.get("review_id")), None)
        if earlier is None:
            raise Refused(f"the full review {full.get('review_id')} of {full['sha'][:7]} is missing from GitHub")
        result["review"] = earlier.get("url")
        marker = verdict_marker(earlier.get("body") or "")
        mine = (producer_version(), state["model"], live_effort() or None)
        if marker is None or marker.sha != full["sha"]:
            raise Refused(f"the full review of {full['sha'][:7]} carries no marker naming that head")
        if (marker.projector, marker.model, marker.effort) != mine:
            raise Refused(f"the full review of {full['sha'][:7]} was made by "
                          f"{producer(marker.projector, marker.model, marker.effort)}, and this run is "
                          f"{producer(*mine)}")
        open_findings = census(repo, number)["open"]
        if open_findings:
            raise Refused(f"{open_findings} finding thread{'' if open_findings == 1 else 's'} "
                          f"{'is' if open_findings == 1 else 'are'} open")
        if not full.get("base"):
            raise Refused(f"the change cannot be measured: loop {loop}'s record holds no merge base for the "
                          f"full review of {full['sha'][:7]}, as a record an earlier release wrote does not")
        try:
            measured = measure(Path(state["checkout"]), full["sha"], full["base"], sha, state["base"])
        except Unmeasurable as exc:
            raise Refused(f"the change cannot be measured: {exc}") from exc
        result.update(kind=measured.kind, unchanged_commits=measured.unchanged_commits,
                      conflicts=measured.conflicts, insertions=measured.insertions, deletions=measured.deletions,
                      files=measured.files, patch=measured.patch)
        if measured.unreadable:
            raise Refused("the change touches a binary file, a symlink, or a submodule: "
                          + ", ".join(measured.unreadable))
        if full["base"] != state["base"] and not gate_passed(state):
            result["needs_gate"] = True
            raise Refused("the merge base moved, and no `project review gate` run on this head has exited 0")
    except Refused as refusal:
        result["reason"] = str(refusal)
        return result
    result["incremental"] = True
    return result


def moved_change(state: dict) -> dict:
    """The pull request's own change from the head this review moved from to the head it is on now.

    A review that `move` carried to a new head has already read the head it left, so it reads this change
    in place of the whole pull request again. `gate_passed` says whether the last gate run passed on the
    head it left, and `base_moved` whether the merge base moved since that head, since together they
    decide whether the gate's result there still speaks for the new head."""
    result: dict = {"measured": False, "reason": None, "from": None, "base_moved": None, "gate_passed": None,
                    "kind": None, "unchanged_commits": None, "conflicts": None, "insertions": None,
                    "deletions": None, "files": [], "unreadable": [], "patch": ""}
    moved = state.get("moved_from")
    if not moved:
        result["reason"] = f"the review has not moved from {state['sha'][:7]}, the head `setup` set it up on"
        return result
    gate_record = state.get("gate") or {}
    result.update({"from": moved["sha"], "base_moved": moved["base"] != state["base"],
                   "gate_passed": gate_record.get("sha") == moved["sha"] and gate_record.get("exit_code") == 0})
    try:
        measured = measure(Path(state["checkout"]), moved["sha"], moved["base"], state["sha"], state["base"])
    except Unmeasurable as exc:
        result["reason"] = f"the change cannot be measured: {exc}"
        return result
    result.update(asdict(measured), measured=True)
    return result


def interdiff_lines(result: dict, base_ref: str) -> list[str]:
    """`review interdiff`'s output without --json: what it found, the verdict on the rules, and the patch."""
    lines = []
    if result["from"]:
        lines.append(f"earlier full review: {result['from'][:7]}" + (f", {result['review']}" if result["review"] else ""))
    lines += measured_lines(result, base_ref)
    if result["incremental"]:
        lines.append("incremental: every rule passes")
    else:
        lines.append(f"refused: {result['reason']}" + (" (needs_gate)" if result["needs_gate"] else ""))
    return lines + patch_lines(result)


def moved_lines(result: dict, base_ref: str) -> list[str]:
    """`review interdiff --since-move`'s output without --json: the head the review moved from, the change
    since it, what that means for the gate, and the patch."""
    lines = [f"moved from: {result['from'][:7]}"] if result["from"] else []
    lines += measured_lines(result, base_ref)
    if result["from"]:
        lines.append(f"merge base: {'moved' if result['base_moved'] else 'unchanged'}")
        lines.append(f"gate: {'passed' if result['gate_passed'] else 'no passing run'} at {result['from'][:7]}")
    if result["unreadable"]:
        lines.append(f"unreadable: {', '.join(result['unreadable'])}")
    if not result["measured"]:
        lines.append(f"refused: {result['reason']}")
    return lines + patch_lines(result)


def measured_lines(result: dict, base_ref: str) -> list[str]:
    """How the head moved, any conflicted paths, and the change's size, once the change was measured."""
    if not result["kind"]:
        return []
    kind = KINDS[result["kind"]].format(base=base_ref)
    if result["unchanged_commits"] is not None:
        kind += ("; every reviewed commit carried over unchanged" if result["unchanged_commits"]
                 else "; a reviewed commit changed")
    lines = [f"kind: {kind}"]
    if result["conflicts"]:
        lines.append(f"conflicts: {', '.join(result['conflicts'])}")
    return lines + [f"change: {change_size(result)}"]


def patch_lines(result: dict) -> list[str]:
    return ["", result["patch"].rstrip("\n")] if result["patch"] else []


def change_size(result: dict) -> str:
    count = len(result["files"])
    return f"+{result['insertions']} −{result['deletions']} lines in {count} file{'' if count == 1 else 's'}"


# Publishing

PLACEHOLDERS = ("took", "seconds", "sha", "short_sha", "census")
PLACEHOLDER = re.compile(r"\{(" + "|".join(PLACEHOLDERS) + r")\}")
# Code the body quotes is left exactly as written: fenced blocks, then inline spans.
CODE = re.compile(r"^(```|~~~).*?^\1[^\n]*$|`[^`\n]+`", re.S | re.M)
# An inline span that holds a placeholder and nothing else asks for the value in code font,
# as `{short_sha}` does, so it is filled; a placeholder inside longer code is quoted code.
LONE_PLACEHOLDER = re.compile(r"`" + PLACEHOLDER.pattern + r"`")
# A comment of Projector's own at the start of a line, as a review or finding carries it.
OWN_MARKER = re.compile(r"^\s*<!--\s*projector-(review|finding|incremental|suggestions|follow-ups)\b", re.M)
SIGNATURE = re.compile(
    r"^" + re.escape(MARK) + r" \*\*Projector review\*\* of `[0-9a-f]{7}` · `[^`\n]+` · model `[^`\n]+` · "
    r"(?:effort `[^`\n]+` · )?\*\*(CLEAN|CHANGES REQUESTED)\*\* · (?:incremental from `[0-9a-f]{7}` · )?"
    r"took (\d+m \d{2}s|\d+h \d{2}m)( over \d+ heads)?$"
)
# A review's marker line. Publish writes `projector=` and `clean`, but a marker an earlier release wrote
# may name no version or spell a clean verdict `approved`, and it still reads as the verdict it gives. Every
# earlier release reads a marker holding a field it does not know as no verdict, so a new fact about a review
# goes on a line of its own, as the incremental line and the suggestions and follow-ups counts do.
MARKER = re.compile(
    r"^<!-- projector-review v=1 verdict=(clean|approved|changes-requested) (?:projector=(\S+) )?model=(\S+) "
    r"(?:effort=(\S+) )?sha=([0-9a-f]{40}) findings=\d+ seconds=\d+ covered=\d+/\d+ -->$"
)
# How a head moved since the full review, by kind: `interdiff` prints the phrase, and an incremental
# review's lead names every kind but a push as "across a <phrase>".
KINDS = {"push": "push", "merge": "merge of {base}", "retarget": "retarget onto {base}",
         "rebase": "rebase onto {base}", "rewrite": "rewrite of its commits"}
# The line after an incremental review's marker, naming the full review it builds on.
INCREMENTAL = re.compile(
    r"^<!-- projector-incremental v=1 from=([0-9a-f]{40}) kind=(" + "|".join(KINDS) + r") "
    r"insertions=\d+ deletions=\d+ files=\d+ conflicts=\d+ -->$"
)
HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", re.M)
PRIORITY_HEADER = re.compile(r"^\*\*(P1|P2) · [^\n]+\*\*")
VERDICT_WORDS = {"clean": "CLEAN", "changes-requested": "CHANGES REQUESTED"}
INCREMENTAL_BODY_LIMIT = 600


@dataclass(frozen=True)
class Verdict:
    """What a review's marker says: the verdict, the head it judged, what produced it, and, for an
    incremental review, the head of the full review it builds on. `projector` is None for a marker
    that names no version."""

    verdict: str
    sha: str
    projector: Optional[str]
    model: str
    effort: Optional[str]
    incremental_from: Optional[str]


def verdict_marker(body: str) -> Optional[Verdict]:
    """The verdict a review body's marker line carries, or None when no line is a marker.

    The verdict is `clean` or `changes-requested`, so a marker that spells a
    clean verdict `approved` reads as `clean`. An incremental review's line
    counts only directly after the marker, where publish writes it."""
    lines = [line.strip() for line in body.splitlines()]
    for i, line in enumerate(lines):
        marker = MARKER.match(line)
        if marker is None:
            continue
        verdict, projector, model, effort, sha = marker.groups()
        incremental = INCREMENTAL.match(lines[i + 1]) if i + 1 < len(lines) else None
        return Verdict("clean" if verdict == "approved" else verdict, sha, projector, model, effort,
                       incremental.group(1) if incremental else None)
    return None


def duration(seconds: int, heads: int) -> str:
    """How long the review took, as the signature line writes it: minutes and seconds
    under an hour, hours and minutes past it, and how many heads the time covers."""
    if seconds < 3600:
        text = f"{seconds // 60}m {seconds % 60:02d}s"
    else:
        text = f"{seconds // 3600}h {seconds % 3600 // 60:02d}m"
    return text + (f" over {heads} heads" if heads > 1 else "")


def elapsed(created_at: str, at: datetime) -> int:
    """Whole seconds from the start comment's `created_at` to `at`, both in UTC."""
    return max(0, int((at - parse_time(created_at)).total_seconds()))


def diff_lines(repo: str, number: int) -> dict[str, list[tuple[int, int]]]:
    """Each changed file's right-side hunk ranges, from every page of the pull request's files."""
    rows = run_gh(["api", "--paginate", f"repos/{repo}/pulls/{number}/files",
                   "--jq", '.[] | [.filename, (.patch // "")] | @json']).splitlines()
    ranges: dict[str, list[tuple[int, int]]] = {}
    for row in rows:
        if not row.strip():
            continue
        path, patch = json.loads(row)
        spans = ranges.setdefault(path, [])
        for start, count in HUNK.findall(patch):
            count = 1 if count == "" else int(count)
            if count:
                spans.append((int(start), int(start) + count - 1))
    return ranges


def load_threads(path: Optional[Path]) -> list[dict]:
    if path is None:
        return []
    if not path.is_file():
        raise ReviewError(f"the threads file {path} does not exist; write the findings there first")
    try:
        threads = json.loads(path.read_text(encoding="utf-8") or "[]")
    except ValueError as exc:
        raise ReviewError(f"the threads file {path} is not JSON: {exc}") from exc
    if not isinstance(threads, list):
        raise ReviewError(f"the threads file {path} must hold a list of findings")
    return threads


def listed_kind(entry: object) -> Optional[Listing]:
    """The listing an entry of the threads file belongs to, a P3 to the suggestions and a follow-up to the
    follow-ups, which `publish` lists in the body rather than posting, or None for a finding it posts."""
    priority = entry.get("priority") if isinstance(entry, dict) else None
    return next((listing for listing in LISTINGS if listing.priority == priority), None)


def check_threads(threads: list[dict], ranges: dict[str, list[tuple[int, int]]]) -> None:
    """Refuse a P1 or P2 finding GitHub could not anchor or a reader could not act on. `listing_entries`
    checks the P3 and follow-up entries."""
    for i, t in enumerate(threads, 1):
        where = f"finding {i}"
        if not isinstance(t, dict):
            raise ReviewError(f"{where} is not an object with path, line, priority, and body")
        if listed_kind(t):
            continue
        path, line, priority, body = t.get("path"), t.get("line"), t.get("priority"), t.get("body") or ""
        if not path or not isinstance(line, int) or isinstance(line, bool) or line < 1:
            raise ReviewError(f"{where} needs a path and a line number (got {path!r}:{line!r}); "
                              "anchor it to a line the diff changes")
        spans = ranges.get(path)
        if spans is None:
            raise ReviewError(f"{where}: {path} is not a file this pull request changes, or GitHub has no "
                              "patch for it; anchor the finding to a changed line")
        if not any(a <= line <= b for a, b in spans):
            listed = ", ".join(f"{a}-{b}" for a, b in spans) or "none"
            raise ReviewError(f"{where}: {path}:{line} is outside the pull request's diff hunks ({listed}); "
                              "anchor it to a changed line")
        if priority not in ("P1", "P2"):
            raise ReviewError(f"{where}: priority must be P1, P2, P3, or follow-up")
        if OWN_MARKER.search(body):
            raise ReviewError(f"{where}: leave the finding marker out of the body; publish writes it with "
                              "the head's SHA")
        header = PRIORITY_HEADER.match(body)
        if not header or header.group(1) != priority:
            raise ReviewError(f"{where}: the body must open with `**{priority} · <what goes wrong>**`")
        if "**Fix:**" not in body:
            raise ReviewError(f"{where}: the body must carry a `**Fix:**` line")


# Suggestions and follow-ups

# A line that ends a listed section: another heading, a line in bold, or a `Label:` line such as `What was checked:`.
SECTION_END = re.compile(r"^(?:#{1,6}(?:\s|$)|\*\*[^*\n].*\*\*:?$|[A-Z][^:\n]*:$)")
# A list item's indent and text.
LIST_ITEM = re.compile(r"^(\s*)(?:[-*+]|\d+[.)])\s+(.*)$")
FENCE = re.compile(r"^(```|~~~)")
# The file and line a listed item opens with: in code font, as `publish` writes it, or bare as path:line.
CODE_PLACE = re.compile(r"`([^`\s:]+)(?::(\d+)(?:[-–]\d+)?)?`(\s*:)?")
BARE_PLACE = re.compile(r"([^`\s:]+):(\d+)(?:[-–]\d+)?(?=[\s:,;.]|$)")
# What joins that place to the item's text.
SEPARATOR = re.compile(r"^\s*(?:[:,;.—–]|--?(?=\s))?\s*")
LISTED_PATH = re.compile(r"[^\s`:]+")


def section_label(name: str) -> re.Pattern:
    """The label that opens a listed section named `name`, in every form a reviewer has written one: a heading
    of level 1 to 4, a line in bold, or a plain `Name:` line, in any case, with an aside such as `(P3)`."""
    named = rf"{name}(?:\s*\([^)\n]*\))?"
    return re.compile(rf"^(?:#{{1,4}}\s*{named}:?|\*\*{named}:?\*\*:?|{named}:)$", re.I)


@dataclass(frozen=True)
class Listing:
    """A kind of item a review lists in its body rather than posting as a thread. `priority` is the threads
    file's priority that gives one, and `heading` the label of the section `publish` writes. `label` opens
    that section in every form a reviewer has written it, and `count` matches the line `publish` writes
    directly before the label, counting its items. The count is a line of its own rather than a field of
    the review's marker, which every earlier release would then read as no verdict."""
    priority: str
    heading: str
    label: re.Pattern
    count: re.Pattern

    @property
    def marker(self) -> str:
        return f"projector-{self.heading.lower()}"


# A change the code is correct without, which `fix-pr` implements or defers on the pull request.
SUGGESTIONS = Listing("P3", "Suggestions", section_label("suggestions"),
                      re.compile(r"^<!-- projector-suggestions v=1 count=(\d+) -->$", re.M))
# A defect or a change outside the pull request's scope, which `fix-pr` takes on once the pull request merges.
FOLLOW_UPS = Listing("follow-up", "Follow-ups", section_label("follow[- ]?ups"),
                     re.compile(r"^<!-- projector-follow-ups v=1 count=(\d+) -->$", re.M))
LISTINGS = (SUGGESTIONS, FOLLOW_UPS)


def listing_entries(threads: list, listing: Listing) -> list[dict]:
    """The threads file's entries of `listing`'s priority, as `publish` lists them in the review body: each its
    `path`, its `line` or None, and its `body` joined onto one line as its `text`. Refuses an entry the list
    could not show as `section` writes it."""
    entries = []
    kind = listing.priority
    for i, t in enumerate(threads, 1):
        if listed_kind(t) is not listing:
            continue
        where, path, line, body = f"finding {i}", t.get("path"), t.get("line"), t.get("body")
        text = " ".join(part.strip() for part in body.splitlines() if part.strip()) if isinstance(body, str) else ""
        if not isinstance(path, str) or not LISTED_PATH.fullmatch(path):
            raise ReviewError(f"{where} is a {kind} and needs the path of the file it names, with no space, "
                              f"colon, or backtick (got {path!r})")
        if line is not None and (not isinstance(line, int) or isinstance(line, bool) or line < 1):
            raise ReviewError(f"{where}: a {kind}'s line is a line number, or left out (got {line!r})")
        if not text:
            raise ReviewError(f"{where}: a {kind} needs a body that says the change")
        if re.search(r"<!--\s*projector-", text):
            raise ReviewError(f"{where}: leave Projector's markers out of a {kind}'s body")
        entries.append({"path": path, "line": line, "text": text})
    return entries


def place(item: dict) -> str:
    """The file and line a listed item names, as `path:line`, or `path` when it names no line."""
    return item["path"] + ("" if item["line"] is None else f":{item['line']}")


def section(entries: list[dict], listing: Listing) -> str:
    """The section `publish` lists `entries` in, in the one form `method.md` § 7 gives: a heading and an item
    per entry, opening with its `path:line` in code font."""
    return f"### {listing.heading}\n\n" + "\n".join(f"- `{place(entry)}`: {entry['text']}" for entry in entries)


def find_label(lines: list[str], listing: Listing) -> Optional[int]:
    """The index of the first line outside fenced code that opens `listing`'s section, or None."""
    fenced = False
    for i, line in enumerate(lines):
        if FENCE.match(line.strip()):
            fenced = not fenced
        elif not fenced and listing.label.match(line.strip()):
            return i
    return None


def with_counts(body: str) -> str:
    """`body` with the line that counts each listed section's items directly before its label, leaving out a
    section that lists none."""
    for listing in LISTINGS:
        items = parse_listing(body, listing)
        if items:
            lines = body.splitlines()
            lines.insert(find_label(lines, listing), f"<!-- {listing.marker} v=1 count={len(items)} -->")
            body = "\n".join(lines)
    return body


def parse_listing(body: str, listing: Listing) -> Optional[list[dict]]:
    """The items of a review body's section for `listing`, each its `path` and `line`, None where the item
    names none, and its `text`, or None when the body has no such section.

    The section opens at the first line outside fenced code that `listing.label` matches, and ends at a line
    `SECTION_END` matches or at a paragraph after a blank line. Each list item at the first item's indent is
    one item, and the lines under it, a deeper list included, join its text."""
    lines = body.splitlines()
    start = find_label(lines, listing)
    if start is None:
        return None
    items: list[list[str]] = []
    indent: Optional[int] = None
    blank = fenced = False
    for line in lines[start + 1:]:
        stripped = line.strip()
        fence = bool(FENCE.match(stripped))
        fenced = fenced != fence
        item = LIST_ITEM.match(line)
        if fenced or fence:
            if items:
                items[-1].append(stripped)
        elif item and (indent is None or len(item.group(1)) <= indent):
            indent = len(item.group(1)) if indent is None else indent
            items.append([item.group(2).strip()])
            blank = False
        elif not stripped:
            blank = True
        elif SECTION_END.match(stripped) or blank and items and not line[0].isspace():
            break
        elif items:
            items[-1].append(stripped)
            blank = False
    return [listed_item(" ".join(parts)) for parts in items]


def listed_item(text: str) -> dict:
    """A listed item's `path`, `line`, and `text`, from an item that opens with the place it names, or with
    neither when it opens with none. A code span opens with a place when it holds a line number, a `/` or a
    `.`, or a colon follows it."""
    code, bare = CODE_PLACE.match(text), BARE_PLACE.match(text)
    if code and (code.group(2) or code.group(3) or re.search(r"[/.]", code.group(1))):
        path, line, rest = code.group(1), code.group(2), text[code.end():]
    elif bare:
        path, line, rest = bare.group(1), bare.group(2), text[bare.end():]
    else:
        return {"path": None, "line": None, "text": text}
    return {"path": path, "line": int(line) if line else None, "text": SEPARATOR.sub("", rest)}


def listed_count(review: dict, listing: Listing) -> int:
    """How many items of `listing` a review lists: the count `publish` wrote before their label, or, in a
    review an earlier release published, the items of its body's section."""
    body = review.get("body") or ""
    found = listing.count.search(body)
    return int(found.group(1)) if found else len(parse_listing(body, listing) or [])


def with_full_review(review: dict, reviews: list[dict]) -> list[dict]:
    """The reviews whose suggestions stand with `review`: `review` itself and, when it is incremental, the full
    review among `reviews` that its lead links, whose suggestions it leaves unrepeated."""
    body = review.get("body") or ""
    marker = verdict_marker(body)
    link = FULL_REVIEW_LINK.search(body) if marker is not None and marker.incremental_from else None
    full = next((r for r in reviews if link and r.get("url") == link.group(1)), None)
    return [review] if full is None else [review, full]


def reviewer_reviews(repo: str, number: int, reviewer: str) -> list[dict]:
    """Every Projector review the reviewer posted on the pull request, from every page, each with
    its `id`, `url`, `at`, and `body`."""
    rows = run_gh(["api", "--paginate", f"repos/{repo}/pulls/{number}/reviews",
                   "--jq", f'.[] | select(.user.login == "{reviewer}") '
                           '| select(.body // "" | contains("projector-review")) '
                           '| {id, url: .html_url, at: .submitted_at, body} | @json']).splitlines()
    return [json.loads(row) for row in rows if row.strip()]


def standing_change_requests(repo: str, number: int, reviewer: str) -> list[dict]:
    """The reviewer's Projector `REQUEST_CHANGES` reviews that still hold `reviewDecision`, each with its
    `id` and `url`: those whose body carries a verdict marker, which nobody dismissed and no later
    approval by the account replaced."""
    rows = run_gh(["api", "--paginate", f"repos/{repo}/pulls/{number}/reviews",
                   "--jq", f'.[] | select(.user.login == "{reviewer}") '
                           '| select(.state == "APPROVED" or .state == "CHANGES_REQUESTED") '
                           '| {id, url: .html_url, state, body} | @json']).splitlines()
    standing = []
    for review in (json.loads(row) for row in rows if row.strip()):
        if review["state"] == "APPROVED":
            standing = []
        elif review["state"] == "CHANGES_REQUESTED" and verdict_marker(review.get("body") or "") is not None:
            standing.append({"id": review["id"], "url": review["url"]})
    return standing


def dismiss(repo: str, number: int, reviewer: str, requests: list[dict], message: str, token: str) -> list[int]:
    """Dismiss each change request as the reviewer, then read them back, and return their ids."""
    for request in requests:
        try:
            run_gh(["api", "-X", "PUT", f"repos/{repo}/pulls/{number}/reviews/{request['id']}/dismissals",
                    "-f", f"message={message}", "-f", "event=DISMISS"], token)
        except ReviewError as exc:
            raise ReviewError(f"could not dismiss change request {request['id']} ({exc}); dismiss it at "
                              f"{request['url']} and run publish again") from exc
    ids = [request["id"] for request in requests]
    left = [request for request in standing_change_requests(repo, number, reviewer) if request["id"] in ids]
    if left:
        raise ReviewError(f"change request {left[0]['id']} still stands after its dismissal; dismiss it at "
                          f"{left[0]['url']} and run publish again")
    return ids


def read_record(root: Path, loop: str) -> list[dict]:
    record = loop_record(root, loop)
    return json.loads(record.read_text(encoding="utf-8")) if record.is_file() else []


def check_collision(root: Path, state: dict, loop: Optional[str], second: Optional[int], body: str,
                    reviews: list[dict]) -> None:
    """The collision check review-pr § Publish one review describes, read from the loop's record.

    `reviews` is the reviewer's listing from `reviewer_reviews`. A verdict on the head is any whose
    marker names it, in this loose form so a marker in an older shape still collides. Only a verdict by
    this model collides, or one whose marker names no model, since another model is a second opinion."""
    on_head = re.compile(f"projector-review .* sha={state['sha']}.*")
    model = identity(state["model"])

    def same_model(body: str) -> bool:
        marker = on_head.search(body)
        named = marker and re.search(r"\bmodel=(\S+)", marker.group(0))
        return bool(marker) and (not named or identity(named.group(1)) == model)

    earlier = [r["id"] for r in reviews if same_model(r.get("body") or "")]
    if loop is not None:
        mine = {r["review_id"] for r in read_record(root, loop)
                if r.get("repo") == state["repo"] and r.get("number") == state["number"]}
        others = [i for i in earlier if i not in mine]
        if others:
            raise ReviewError(
                f"the reviewer already has a verdict by model {state['model']} on {state['sha'][:7]} that loop "
                f"{loop} did not publish (review {', '.join(map(str, others))}); another loop of the same model is "
                "reviewing this pull request, so ask the user which one continues")
        if any(i in mine for i in earlier) and not state.get("rereview"):
            raise ReviewError(
                f"loop {loop} already published a verdict on {state['sha'][:7]}; a re-review of this head "
                f"starts with `project review setup {state['number']} --rereview`")
        return
    if earlier:
        if second not in earlier:
            raise ReviewError(
                f"the reviewer already has a verdict by model {state['model']} on {state['sha'][:7]} "
                f"(review {', '.join(map(str, earlier))}); ask the user, and if they want a second one pass "
                "--second-verdict with that review's id")
        if str(second) not in body:
            raise ReviewError(f"a second verdict must name the earlier review {second} in its body")


# The newest verdict

# Anyone can review a public repository's pull request, so there, beside the reviewer's own, a verdict
# counts only from an account the repository lets in. Only an account that can see a private or internal
# repository can review its pull requests, so there every review counts. That matters because GitHub hides
# a private organization membership from a token that cannot see it, such as a workflow's GITHUB_TOKEN, and
# reports that member's reviews with a lower association.
TRUSTED = ("OWNER", "MEMBER", "COLLABORATOR")
CLOSED = ("private", "internal")


def review_counts(association: Optional[str], visibility: Optional[str]) -> bool:
    """Whether a review whose author has `association` can sign a pull request off or set its status on the
    site, in a repository of `visibility`: GitHub's `public`, `private`, or `internal`, in either case, or
    None when it is unknown. An unknown visibility counts as public."""
    return (visibility or "").lower() in CLOSED or association in TRUSTED


def repo_visibility(pr: dict) -> Optional[str]:
    """The visibility of the repository that `pr`, a pull request as GitHub's REST API returns it, targets,
    or None when it does not say."""
    return ((pr.get("base") or {}).get("repo") or {}).get("visibility")


def verdicts(repo: str, number: int, reviewer: str, visibility: Optional[str],
             also: tuple[str, ...] = ()) -> list[dict]:
    """Every Projector review on the pull request that can be its head's newest verdict, from every page:
    the reviewer's, those of each login in `also`, and any other that `review_counts` counts in a repository
    of `visibility`. Each has its `id`, `url`, `at`, `login`, and `body`."""
    rows = run_gh(["api", "--paginate", f"repos/{repo}/pulls/{number}/reviews",
                   "--jq", '.[] | select(.body // "" | contains("projector-review")) '
                           '| {id, url: .html_url, at: .submitted_at, login: .user.login, '
                           'association: .author_association, body} | @json']).splitlines()
    return counted_reviews([json.loads(row) for row in rows if row.strip()], reviewer, visibility, also)


def counted_reviews(reviews: list[dict], reviewer: str, visibility: Optional[str],
                    also: tuple[str, ...] = ()) -> list[dict]:
    """The reviews among `reviews` that can give a verdict: the reviewer's, those of each login in `also`, which
    `review.reviewers` names, and any other that `review_counts` counts by its `association` in a repository of
    `visibility`. Each review names its author as `login`."""
    named = {login.lower() for login in (reviewer, *also) if login}
    return [r for r in reviews
            if (r.get("login") or "").lower() in named or review_counts(r.get("association"), visibility)]


def extra_reviewers(setting: object) -> tuple[str, ...]:
    """The logins `review.reviewers` names, separated by commas, whose Projector verdicts count beside the
    reviewer's and those of the repository's own accounts."""
    return parse_checks(setting) if isinstance(setting, str) else ()


def newest_verdicts(head: str, reviews: list[dict]) -> list[dict]:
    """Each account's newest Projector verdict by each model on `head` among `reviews`, newest first, so the
    first is the head's newest verdict, whichever account and model gave it. Each has the `model`, by
    identity, its `verdict`, the `review` id, `url`, `at`, and `login` of the review that gave it, and how
    many `suggestions` stand with that review, as `with_full_review` finds them.

    One entry per account, not per model, because a reviewer is a model within an account: a teammate whose
    session runs the same model must not hide the verdict a reviewing session looks for as its own."""
    newest: dict[tuple[str, str], tuple[dict, dict]] = {}

    def order(entry: dict) -> tuple[datetime, int]:
        return parse_time(entry["at"]), entry["review"] or 0

    for found in reviews:
        marker = verdict_marker(found.get("body") or "")
        if marker is None or marker.sha != head or not found.get("at"):
            continue
        entry = {"model": identity(marker.model), "verdict": marker.verdict, "review": found.get("id"),
                 "url": found.get("url"), "at": found["at"], "login": found.get("login")}
        key = (entry["model"], (entry["login"] or "").lower())
        known = newest.get(key)
        if known is None or order(entry) >= order(known[0]):
            newest[key] = (entry, found)
    for entry, found in newest.values():
        entry["suggestions"] = sum(listed_count(r, SUGGESTIONS) for r in with_full_review(found, reviews))
    return sorted((entry for entry, _ in newest.values()), key=order, reverse=True)


def suggesting_reviews(head: str, reviews: list[dict]) -> list[dict]:
    """The reviews among `reviews` whose suggestions `fix-pr` decides on `head`: those `with_full_review` finds
    for each verdict `newest_verdicts` gives, newest first, each once."""
    by_id = {r.get("id"): r for r in reviews}
    chosen = {found.get("id"): found for entry in newest_verdicts(head, reviews)
              for found in with_full_review(by_id[entry["review"]], reviews)}
    return list(chosen.values())


FINDING_MODEL = re.compile(r"<!--\s*projector-finding\b[^>]*?\smodel=(\S+) -->")


def thread_model(thread: dict) -> Optional[str]:
    """The model a finding thread's marker names, or None for one an earlier release opened."""
    found = FINDING_MODEL.search(thread["comments"][0]["body"]) if thread["comments"] else None
    return found.group(1) if found else None


def status(repo: str, number: int, reviewer: str, also: tuple[str, ...] = ()) -> dict:
    """The newest Projector verdict on the pull request's current head, with each account's newest verdict by
    each model on it, every open Projector finding thread, whether the head is `signed_off` as `sign_off`
    decides, the Projector `labels` on the pull request, and the `projector/review` status on the head as
    `check`. Its `suggestions` count those `review suggestions` lists for the head."""
    pr = read_pull_request(repo, number)
    head = pr["head"]["sha"]
    found = verdicts(repo, number, reviewer, repo_visibility(pr), also)
    threads = [t for t in census(repo, number)["threads"] if not t["resolved"]]
    verdict = sign_off(head, found, len(threads))
    newest = verdict["newest"]
    return {"repo": repo, "number": number, "head": head, "draft": bool(pr.get("draft")),
            "verdict": newest["verdict"] if newest else "unreviewed", "newest": newest, "models": verdict["models"],
            "suggestions": sum(listed_count(r, SUGGESTIONS) for r in suggesting_reviews(head, found)),
            "open_threads": [{"path": t["path"], "line": t["line"], "model": thread_model(t)} for t in threads],
            "signed_off": verdict["signed_off"], "labels": sorted(label_names(pr) & LABELS.keys()),
            "check": commit_status(repo, head)}


def status_lines(result: dict) -> list[str]:
    """`review status` without --json: the newest verdict on the head, each account's and model's when several
    gave one, naming the account where two share a model, each with the number of suggestions standing with
    it when there are any, the open threads, and whether the head is signed off, with the labels and status."""
    newest = result["newest"]
    count = newest["suggestions"] if newest else 0
    listing = f" with {count} suggestion{'' if count == 1 else 's'}" if count else ""
    lines = [f"#{result['number']} at {result['head'][:7]}: {result['verdict']}{listing}"
             + (f" from {newest['model']}, {newest['url'] or 'review ' + str(newest['review'])}" if newest else "")]
    rows = result["models"]
    if len(rows) > 1:
        shared = Counter(row["model"] for row in rows)
        names = [row["model"] + (f" ({row['login']})" if shared[row["model"]] > 1 else "") for row in rows]
        width = max(len(name) for name in names) + 3
        for row, name in zip(rows, names):
            at = parse_time(row["at"]).strftime("%H:%M UTC")
            count = row["suggestions"]
            listing = f", {count} suggestion{'' if count == 1 else 's'}" if count else ""
            lines.append(f"  {name:<{width}}{row['verdict']:<20}review {row['review']}, {at}{listing}")
    threads = result["open_threads"]
    if threads:
        named = ", ".join(f"{t['path']}:{t['line']}" + (f" ({t['model']})" if t["model"] else "") for t in threads)
        lines.append(f"  {len(threads)} open finding thread{'' if len(threads) == 1 else 's'}: {named}")
    shown = [("signed off" if result["signed_off"] else "not signed off") + (", a draft" if result["draft"] else "")]
    shown.append("labeled " + ", ".join(result["labels"]) if result["labels"] else "no Projector label")
    if result["check"]:
        shown.append(f"{REVIEW_CONTEXT} {result['check']}")
    lines.append("  " + "; ".join(shown))
    return lines


def suggestions(repo: str, number: int, reviewer: str, also: tuple[str, ...] = ()) -> list[dict]:
    """`review suggestions`: the suggestions `fix-pr` decides on the pull request's current head, from the
    reviews `suggesting_reviews` picks among those `status` counts, which `status` counts them from too. Each
    has its review's `url` and the head `sha` that review's marker names, and the item's `path`, `line`, and
    `text`."""
    pr = read_pull_request(repo, number)
    reviews = suggesting_reviews(pr["head"]["sha"], verdicts(repo, number, reviewer, repo_visibility(pr), also))
    return listed_items(reviews, SUGGESTIONS)


def follow_ups(repo: str, number: int, reviewer: str, also: tuple[str, ...] = ()) -> list[dict]:
    """`review follow-ups`: the follow-ups `fix-pr` takes on once the pull request merges, as `follow_up_items`
    finds them among the reviews `status` counts."""
    pr = read_pull_request(repo, number)
    return follow_up_items(verdicts(repo, number, reviewer, repo_visibility(pr), also))


def follow_up_items(reviews: list[dict]) -> list[dict]:
    """The follow-ups every Projector review among `reviews` lists, whichever head it read, oldest first, each
    once however many reviews list it. A follow-up names code outside the change, so a later push leaves it
    standing, and a review of that later head need not list it again."""
    ordered = sorted((r for r in reviews if verdict_marker(r.get("body") or "")), key=lambda r: r.get("at") or "")
    seen: set[tuple] = set()
    items = []
    for item in listed_items(ordered, FOLLOW_UPS):
        key = (item["path"], item["line"], item["text"])
        if key not in seen:
            seen.add(key)
            items.append(item)
    return items


def listed_items(reviews: list[dict], listing: Listing) -> list[dict]:
    """The items of `listing` each of `reviews` lists, in order. Each has its review's `url` and the head `sha`
    that review's marker names, and the item's `path`, `line`, and `text`."""
    return [{"url": r.get("url"), "sha": verdict_marker(r.get("body") or "").sha, **item}
            for r in reviews for item in parse_listing(r.get("body") or "", listing) or []]


def listed_text(items: list[dict]) -> str:
    """`review suggestions` and `review follow-ups` without --json: a block for each item, naming the place it
    names and the head of the review it comes from, with its text below."""
    return "\n\n".join(f"{place(item) if item['path'] else '(no file named)'}, in the review of {item['sha'][:7]}: "
                       f"{item['url']}\n{item['text']}" for item in items)


def check_body(body: str) -> None:
    if not body.strip():
        raise ReviewError("the body is empty; write the review below the signature line")
    if OWN_MARKER.search(body) or body.lstrip().startswith(MARK):
        raise ReviewError("leave the signature line and markers out of the body; publish writes them")


def prose(body: str) -> str:
    """The body without its quoted code, keeping each span that holds a placeholder alone."""
    return CODE.sub(lambda m: m.group(0) if LONE_PLACEHOLDER.fullmatch(m.group(0)) else "", body)


def fill(body: str, values: dict[str, str]) -> str:
    """The body with each placeholder in `values` filled, and any other left as written.

    Placeholders are filled only in prose and in a span that holds one alone, so quoted code
    keeps its braces; anything else in braces is the author's text, not a placeholder."""
    def replace(match: re.Match) -> str:
        return values.get(match.group(1), "{" + match.group(1) + "}")

    pieces, last = [], 0
    for code in CODE.finditer(body):
        pieces.append(PLACEHOLDER.sub(replace, body[last:code.start()]))
        lone = LONE_PLACEHOLDER.fullmatch(code.group(0))
        pieces.append(f"`{replace(lone)}`" if lone else code.group(0))
        last = code.end()
    pieces.append(PLACEHOLDER.sub(replace, body[last:]))
    return "".join(pieces)


def heading(state: dict, verdict: str, findings: int, covered: str, at: datetime,
            incremental_from: Optional[str] = None) -> tuple[str, str, dict[str, str]]:
    """The signature line, the marker, and the placeholders' values, from one clock reading, so the
    duration and `seconds=` cannot disagree."""
    seconds = elapsed(state["start_comment"]["created_at"], at)
    took = duration(seconds, state["heads"])
    version, effort = producer_version(), live_effort()
    signature = (f"{MARK} **Projector review** of `{state['sha'][:7]}` · "
                 f"{producer_segments(version, state['model'], effort)}"
                 f"**{VERDICT_WORDS[verdict]}** · "
                 + (f"incremental from `{incremental_from[:7]}` · " if incremental_from else "")
                 + f"took {took}")
    marker = (f"<!-- projector-review v=1 verdict={verdict} projector={version} model={state['model']} "
              + (f"effort={effort} " if effort else "")
              + f"sha={state['sha']} findings={findings} seconds={seconds} covered={covered} -->")
    if not SIGNATURE.match(signature) or not MARKER.match(marker):
        raise ReviewError("the signature line or marker does not match review-pr/SKILL.md; check the "
                          f"model in the review's state ({state['model']})")
    values = {"took": took, "seconds": str(seconds), "sha": state["sha"], "short_sha": state["sha"][:7]}
    return signature, marker, values


def compose(state: dict, verdict: str, body: str, covered: str, findings: int, census_line: str,
            at: datetime, entries: dict[Listing, list[dict]]) -> str:
    """The review's text: the signature line and marker, then the body with its placeholders filled, then a
    section for each listing `entries` gives items of, the suggestions before the follow-ups. A body that
    lists suggestions of its own, as one an older skill wrote, publishes as written, but never beside entries
    of the same listing. Either way the line that counts a section's items comes directly before its label."""
    check_body(body)
    if "{census}" not in prose(body):
        raise ReviewError("the body must print the census the verdict rests on; put {census} where it goes, "
                          "outside code")
    for listing in LISTINGS:
        if entries.get(listing) and parse_listing(body, listing) is not None:
            name = listing.heading.lower()
            raise ReviewError(f"the body has a {name} section of its own, and the threads file gives "
                              f"{listing.priority} entries; take the section out of the body, and publish lists "
                              f"the {listing.priority} entries in its place")
    signature, marker, values = heading(state, verdict, findings, covered, at)
    filled = fill(body, dict(values, census=census_line)).strip()
    for listing in LISTINGS:
        if entries.get(listing):
            filled += f"\n\n{section(entries[listing], listing)}"
    return f"{signature}\n\n{marker}\n\n{with_counts(filled)}\n"


def listed(items: list[str]) -> str:
    if len(items) < 3:
        return " and ".join(items)
    return ", ".join(items[:-1]) + ", and " + items[-1]


# The link `incremental_lead` writes to the full review an incremental review builds on.
FULL_REVIEW_LINK = re.compile(r"since the full review of \[`[0-9a-f]{7}`\]\((\S+?)\)")


def incremental_lead(rules: dict, base_ref: str) -> str:
    """The sentence that opens an incremental review: the full review it builds on, how the head
    moved since, the size of the change, and any conflict the author resolved."""
    across = "" if rules["kind"] == "push" else f" across a {KINDS[rules['kind']].format(base=f'`{base_ref}`')}"
    sentence = (f"Incremental review of the change since the full review of [`{rules['from'][:7]}`]"
                f"({rules['review']}){across}: {change_size(rules)}")
    conflicts = [f"`{path}`" for path in rules["conflicts"]]
    if conflicts:
        sentence += (f", with {'a resolved conflict' if len(conflicts) == 1 else 'resolved conflicts'} in "
                     f"{listed(conflicts)}")
    return sentence + "."


def compose_incremental(state: dict, body: str, rules: dict, cross_author: bool, at: datetime) -> str:
    """An incremental review's text: the signature line, the marker and the incremental line, the
    lead, and the reviewer's short body, which may hold every placeholder but `{census}`."""
    check_body(body)
    if "{census}" in prose(body):
        raise ReviewError("an incremental review prints no census; take {census} out of the body")
    count = len(rules["files"])
    signature, marker, values = heading(state, "clean", 0, f"{count}/{count}", at, rules["from"])
    filled = fill(body, values).strip()
    if len(filled) > INCREMENTAL_BODY_LIMIT:
        raise ReviewError(f"the body holds {len(filled)} characters once filled, and an incremental review's "
                          f"holds at most {INCREMENTAL_BODY_LIMIT}; a change that needs more is a full review's")
    incremental = (f"<!-- projector-incremental v=1 from={rules['from']} kind={rules['kind']} "
                   f"insertions={rules['insertions']} deletions={rules['deletions']} files={count} "
                   f"conflicts={len(rules['conflicts'])} -->")
    closing = "\n\nA human approval is what remains." if cross_author else ""
    return (f"{signature}\n\n{marker}\n{incremental}\n\n{incremental_lead(rules, state['base_ref'])}\n\n"
            f"{filled}{closing}\n")


def publish(paths: Paths, loop: Optional[str], verdict: Optional[str], body_path: Path,
            threads_path: Optional[Path], covered: Optional[str], second: Optional[int], allow_approve: bool,
            incremental: bool = False, enabled: bool = True, labels: bool = True,
            also: tuple[str, ...] = ()) -> dict:
    """Submit the review, then re-read it, act on whether the head is signed off, record, delete the start
    comment, and release the lock, in that order. Every refusal leaves the lock held for this review to
    retry, except the fence's: once the lock names another loop, or a loop's lock is gone, the state and
    lock are the new owner's, so `publish` writes neither, checking before each write of the state.

    Acting on the sign-off posts the `projector/review` status on the reviewed commit where the default
    branch requires it, and, with `labels`, sets `clean` and takes `reviewing` off once no other review is
    in progress, in one edit. On another author's pull request a signed-off head dismisses the reviewer's
    standing Projector change requests, because a `COMMENT` review leaves `reviewDecision` where the last of
    them put it. Draft state is the author's, and `publish` never moves it.

    With `incremental`, the review is a clean `COMMENT` that builds on this loop's last full
    review, published only while `incremental_rules` passes, with `enabled` from
    `review.incremental`. The head's newest verdict counts the logins in `also`, which `review.reviewers`
    names, as `status` does."""
    root, number = paths.root, paths.number
    state = read_state(paths)
    loop = loop if loop is not None else state.get("loop")
    repo, sha, reviewer = state["repo"], state["sha"], state["reviewer"]
    if incremental:
        for given, flag in ((threads_path, "--threads"), (covered, "--covered"), (second, "--second-verdict")):
            if given is not None:
                raise ReviewError(f"--incremental takes no {flag}: an incremental review opens no thread, covers "
                                  "the files its change touches, and is never a second verdict")
        if verdict not in (None, "clean"):
            raise ReviewError("an incremental review is always clean; a problem the read finds goes to a full "
                              "review, which files it")
        verdict = "clean"
    else:
        if verdict not in VERDICT_WORDS:
            raise ReviewError("--verdict must be clean or changes-requested" + (f", not {verdict}" if verdict else ""))
        if not re.fullmatch(r"\d+/\d+", covered or ""):
            raise ReviewError("--covered must be <files read>/<files changed>, such as 12/12")
    if fence(paths, sha, loop) is None:
        raise ReviewError(f"no review of {repo}#{number} at {sha[:7]} holds the lock; "
                          f"run `project review setup {number}` again")
    published = state.get("published")
    if published and published.get("sha") == sha and state.get("start_comment"):
        # A publish that submitted and then stopped: finish it rather than post a second review.
        review_id = published["id"]
    else:
        if not body_path.is_file():
            raise ReviewError(f"the body file {body_path} does not exist; compose the review there first")
        body = body_path.read_text(encoding="utf-8")
        threads = load_threads(threads_path)
        entries = {listing: listing_entries(threads, listing) for listing in LISTINGS}
        pr = pull_request(repo, number)
        if pr["head"]["sha"] != sha:
            raise ReviewError(f"the head moved to {pr['head']['sha'][:7]} since {sha[:7]} was set up; "
                              f"run `project review move {number}` and review the new head")
        reviews = reviewer_reviews(repo, number, reviewer)
        check_collision(root, state, loop, second, body, reviews)
        incremental_from = None
        mine = ((pr.get("user") or {}).get("login") or "").lower() == reviewer.lower()
        if incremental:
            rules = incremental_rules(root, state, loop, enabled, reviews)
            if not rules["incremental"]:
                raise ReviewError(f"an incremental review is refused: {rules['reason']}; run the full review "
                                  "on this setup")
            incremental_from = rules["from"]
            text = compose_incremental(state, body, rules, not mine, now())
            event = "COMMENT"
        else:
            check_threads(threads, diff_lines(repo, number) if any(not listed_kind(t) for t in threads) else {})
            threads = [t for t in threads if not listed_kind(t)]
            tally = census(repo, number)
            open_now = tally["open"] + len(threads)
            if verdict == "clean" and open_now:
                raise ReviewError(f"a clean verdict needs no open finding, and {tally['open']} are open and "
                                  f"{len(threads)} are being posted; settle them or request changes")
            if verdict == "changes-requested" and not open_now:
                raise ReviewError("changes-requested needs an open finding or a new one; with none open the head "
                                  "is clean")
            total = tally["total"] + len(threads)
            noun = "thread" if total == 1 else "threads"
            census_line = f"{total} finding {noun}: {tally['resolved']} resolved, {open_now} open"
            text = compose(state, verdict, body, covered, len(threads), census_line, now(), entries)
            if mine or verdict == "clean" and not allow_approve:
                event = "COMMENT"
            elif verdict == "changes-requested":
                event = "REQUEST_CHANGES"
            else:
                # An approval would clear a draft to merge while its author is still working on it.
                event = "COMMENT" if pr.get("draft") else "APPROVE"
        payload = {"commit_id": sha, "event": event, "body": text,
                   "comments": [{"path": t["path"], "line": t["line"], "side": "RIGHT",
                                 "body": f"<!-- projector-finding v=1 priority={t['priority']} sha={sha} "
                                         f"model={state['model']} -->\n{t['body'].strip()}\n"} for t in threads]}
        token = reviewer_token(reviewer)
        paths.folder.mkdir(parents=True, exist_ok=True)
        paths.request.write_text(json.dumps(payload), encoding="utf-8")
        posted = gh_json(["api", "-X", "POST", f"repos/{repo}/pulls/{number}/reviews", "--input",
                          str(paths.request)], token)
        paths.request.unlink(missing_ok=True)
        review_id = posted["id"]
        # Recorded before anything else can fail, so a retry finishes this review rather than
        # posting a second one.
        state["published"] = {"id": review_id, "sha": sha, "verdict": verdict, "event": event,
                              "from": incremental_from, "self": mine}
        with review_mutex(paths.folder):
            check_lock(paths, sha, loop, review_id)
            write_state(paths, state)
    published = state["published"]
    token = reviewer_token(reviewer)
    read = gh_json(["api", f"repos/{repo}/pulls/{number}/reviews/{review_id}"]) or {}
    if f"sha={sha}" not in (read.get("body") or ""):
        raise ReviewError(f"review {review_id} does not carry sha={sha[:7]} when read back; check it on GitHub")
    # The head's newest Projector verdict decides, whichever model gave it: this review, counted as read back
    # whether or not the listing shows it yet, or one another model posted since. A finding thread open now
    # keeps the head from being signed off whatever that verdict says, because another model can post one
    # after this review counted none and before its own verdict landed.
    posted = {"id": review_id, "url": read.get("html_url"), "at": read.get("submitted_at") or now().isoformat(),
              "login": reviewer, "body": read["body"]}
    current = gh_json(["api", f"repos/{repo}/pulls/{number}"]) or {}
    verdict_now, counted = head_sign_off(repo, number, reviewer, sha, current, also, posted)
    newest, signed_off = verdict_now["newest"], verdict_now["signed_off"]
    standing = [] if published.get("self") else standing_change_requests(repo, number, reviewer)
    dismissed = []
    if standing and signed_off:
        dismissed = dismiss(repo, number, reviewer, standing,
                            f"{MARK} The newest verdict on {sha[:7]} is clean: {newest['url']}", token)
    base = current.get("base") or {}
    branch = (base.get("repo") or {}).get("default_branch") or base.get("ref") or ""
    status = post_status(repo, sha, verdict_now, token) if requires_check(repo, branch) else None
    labeled = None
    if labels:
        others = reviews_in_progress(repo, number, reviewer, counted, (state.get("start_comment") or {}).get("id"))
        labeled = label_sign_off(repo, number, sha, current, signed_off, set() if others else {REVIEWING_LABEL},
                                 token)
    if loop is not None:
        with locked(loop_record(root, loop).parent):
            record = read_record(root, loop)
            if not any(r.get("review_id") == review_id for r in record):
                # `base` is the merge base a later incremental review measures from; `from` marks an
                # incremental review, which a later one never builds on.
                record.append({"repo": repo, "number": number, "sha": sha, "review_id": review_id,
                               "verdict": published["verdict"], "published_at": now().isoformat(),
                               "base": state["base"], "from": published.get("from"), "model": state["model"]})
                write_json(loop_record(root, loop), record)
    comment = (state.get("start_comment") or {}).get("id")
    if comment:
        delete_comment(repo, comment, token)
        state["start_comment"] = None
    with review_mutex(paths.folder):
        check_lock(paths, sha, loop, review_id)
        write_state(paths, state)
        paths.lock(sha).unlink(missing_ok=True)
    return {"repo": repo, "number": number, "sha": sha, "review_id": review_id, "verdict": published["verdict"],
            "event": published["event"], "signed_off": signed_off, "status": status, "labels": labeled,
            "dismissed": dismissed, "from": published.get("from"), "newest": newest,
            "open_threads": verdict_now["open_threads"]}
